import json
import os
import unicodedata
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import openpyxl
from bson import ObjectId
from django.test import RequestFactory, SimpleTestCase
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from . import agent, config, db, memory, retrieval, routes, tables, tools, views


def passage(doc_id: str, score: float = 0.9) -> dict:
    return {"_id": doc_id, "content": f"nội dung {doc_id}", "title": "Hợp đồng", "page": 3, "score": score}


class FusionTests(SimpleTestCase):
    def test_document_found_by_both_searches_comes_first(self):
        fused = db.reciprocal_rank_fusion([[passage("a"), passage("b")], [passage("c"), passage("b")]], limit=2)
        self.assertEqual([doc["_id"] for doc in fused], ["b", "a"])

    def test_one_failed_search_is_tolerated_but_not_two(self):
        arguments = ("user_documents_chunking", "v", "t", [0.1], "câu hỏi", 5, "an")
        with patch.object(db, "_vector_search", return_value=[passage("a")]), \
                patch.object(db, "_text_search", side_effect=RuntimeError("no index")):
            self.assertEqual(db._hybrid_search(*arguments)[0]["_id"], "a")
            with patch.object(db, "_vector_search", side_effect=RuntimeError("down")):
                self.assertRaises(RuntimeError, db._hybrid_search, *arguments)


class RerankTests(SimpleTestCase):
    def test_best_scored_passages_are_kept(self):
        documents = [passage(str(i)) for i in range(12)]
        reranker = SimpleNamespace(predict=lambda pairs: [i / 10 for i in range(len(pairs))])
        with patch.object(retrieval, "_get_reranker", return_value=reranker):
            best = [d["_id"] for d in retrieval.rerank("q", documents)]
        self.assertEqual(best, [str(i) for i in range(11, 1, -1)])


class ContextTests(SimpleTestCase):
    def setUp(self):
        # Two files of five passages, two passages per page.
        self.stored = {
            source: [
                {"_id": ObjectId(), "source_file": source, "title": source, "content": f"{source}{i}",
                 "heading": f"Mục {i // 3}", "page": i // 2 + 1}
                for i in range(5)
            ]
            for source in ("a", "b")
        }
        by_id = {row["_id"]: row for rows in self.stored.values() for row in rows}
        for patcher in (
            patch.object(retrieval, "list_passage_ids", side_effect=lambda sources, _: {
                source: [row["_id"] for row in self.stored[source]] for source in sources}),
            patch.object(retrieval, "load_passages", side_effect=lambda ids, _: {i: by_id[i] for i in ids}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def hit(self, source: str, position: int) -> dict:
        row = self.stored[source][position]
        return {**row, "_id": str(row["_id"]), "is_user_document": True}

    def test_hits_come_with_neighbours_without_repeating_text(self):
        context = retrieval.build_context([], [self.hit("b", 4), self.hit("a", 0), self.hit("a", 2)])
        self.assertEqual(
            [doc["content"] for doc in context],
            ["b3\n\nb4", "a0\n\na1\n\na2", "a3"],
        )
        self.assertEqual([doc["page"] for doc in context], ["2-3", "1-2", 2])
        self.assertTrue(all(doc["is_user_document"] for doc in context))

    def test_heading_change_inside_a_source_is_kept(self):
        context = retrieval.build_context([], [self.hit("a", 3)])
        self.assertEqual(context[0]["content"], "a2\n\n## Mục 1\n\na3\n\na4")

    def test_requested_document_is_whole_and_first(self):
        requested = [{"source_file": "a", "is_user_document": True}]
        context = retrieval.build_context(requested, [self.hit("b", 0), self.hit("a", 1)])
        self.assertEqual([doc["source_file"] for doc in context], ["a", "a", "b"])
        self.assertEqual([doc["is_requested"] for doc in context], [True, True, False])

    def test_passage_that_can_not_be_located_is_kept(self):
        reindexed = {**self.hit("a", 0), "_id": str(ObjectId())}
        self.assertEqual(retrieval.build_context([], [passage("x"), reindexed]), [passage("x"), reindexed])


class RequestedDocumentTests(SimpleTestCase):
    def requested(self, query: str, sizes: dict[str, int] | None = None) -> list[str]:
        files = [
            {"source_file": "shared", "names": ["Quy chế 2024.pdf"], "is_own": False, "is_user_document": False},
            {"source_file": "new", "names": ["test"], "is_own": True, "is_user_document": True},
            {"source_file": "old", "names": [unicodedata.normalize("NFD", "Hợp_đồng A.pdf")], "is_own": True,
             "is_user_document": True},
        ]
        with patch.object(retrieval, "count_passages", side_effect=lambda source, _: (sizes or {}).get(source, 10)):
            mentioned = retrieval.find_mentioned_files(query, files)
            return [file["source_file"] for file in retrieval.select_whole_documents(mentioned)]

    def test_named_and_latest_documents(self):
        self.assertEqual(self.requested("So sánh hợp đồng A với Quy chế 2024"), ["shared", "old"])
        self.assertEqual(self.requested("Tóm tắt tài liệu này"), ["new"])
        self.assertEqual(self.requested("Summarize my document"), ["new"])
        self.assertEqual(self.requested("hợp đồng AB có test không?"), [])

    def test_long_or_unindexed_documents_are_not_sent_whole(self):
        limit = retrieval.WHOLE_DOCUMENT_PASSAGES
        self.assertEqual(self.requested("tài liệu này", {"new": limit}), ["new"])
        self.assertEqual(self.requested("tài liệu này", {"new": limit + 1}), [])
        self.assertEqual(self.requested("tài liệu này", {"new": 0}), [])


class SettingsTests(SimpleTestCase):
    def test_missing_proxy_key_is_reported_without_other_secrets(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "other-secret"}):
            os.environ.pop("PROXY_API_KEY", None)
            with self.assertRaisesRegex(ValueError, "PROXY_API_KEY") as caught:
                config.Settings(_env_file=None)
        self.assertNotIn("other-secret", str(caught.exception))


class LlmProxyTests(SimpleTestCase):
    def test_helper_steps_turn_thinking_off(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        with patch.object(tools.requests, "post", return_value=response) as post:
            tools._call_llm_proxy("câu hỏi")
        self.assertEqual(post.call_args.kwargs["json"]["chat_template_kwargs"], {"enable_thinking": False})

    def test_only_temporary_failures_are_repeated(self):
        def status(code: int) -> tools.requests.Response:
            response = tools.requests.Response()
            response.status_code = code
            response._content = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
            return response

        lost = tools.requests.ConnectionError()
        for outcomes, calls, error in (
            ([lost, status(503), status(200)], 3, None),
            ([lost] * 9, tools.LLM_ATTEMPTS, tools.requests.ConnectionError),
            ([status(503)] * 9, tools.LLM_ATTEMPTS, tools.requests.HTTPError),
            ([status(401)] * 9, 1, tools.requests.HTTPError),
            ([tools.requests.ReadTimeout()] * 9, 1, tools.requests.ReadTimeout),
        ):
            with patch.object(tools.requests, "post", side_effect=outcomes) as post, patch.object(tools.time, "sleep"):
                if error:
                    self.assertRaises(error, tools._call_llm_proxy, "câu hỏi")
                else:
                    self.assertEqual(tools._call_llm_proxy("câu hỏi"), "ok")
            self.assertEqual(post.call_count, calls)


class PlanQueryTests(SimpleTestCase):
    history = [HumanMessage(content="Phí của hợp đồng A?"), AIMessage(content="5%")]

    def test_no_llm_call_for_greetings_and_first_questions(self):
        with patch.object(tools, "_call_llm_proxy") as llm:
            self.assertFalse(tools.plan_query("Xin chào!", self.history, "")["needs_retrieval"])
            self.assertEqual(tools.plan_query("Phí là gì?", [], "")["search_query"], "Phí là gì?")
        llm.assert_not_called()

    def test_follow_up_is_rewritten_and_bad_output_keeps_the_question(self):
        good = '```json\n{"query_type": "knowledge_query", "search_query": "Phí của hợp đồng B?"}\n```'
        for answer, expected in ((good, "Phí của hợp đồng B?"), ("not json", "còn B?"), ("[]", "còn B?")):
            with patch.object(tools, "_call_llm_proxy", return_value=answer):
                plan = tools.plan_query("còn B?", self.history, "")
            self.assertEqual((plan["needs_retrieval"], plan["search_query"]), (True, expected))


class ChatTests(SimpleTestCase):
    def setUp(self):
        self.memory = MagicMock()
        self.memory.load_short_term_memory.return_value = [
            HumanMessage(content="câu cũ"),
            AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "1"}]),
            AIMessage(content="trả lời cũ"),
        ]
        self.memory.get_user_preferences.return_value = {"style": "{ngắn}"}
        self.memory.get_conversation_summaries.return_value = []
        self.memory.is_summary_due.return_value = False
        self.ace = MagicMock()
        self.ace.ACEIntegration.get_ace_context.return_value = "quy tắc ACE"
        for patcher in (
            patch.object(agent.MemoryManager, "from_app_config", return_value=self.memory),
            patch.object(agent, "plan_query", return_value={
                "needs_retrieval": True, "query_type": "knowledge_query", "search_query": "đầy đủ"}),
            patch.dict("sys.modules", {"agenticRAG.ace_integration": self.ace}),
            patch.object(agent, "list_readable_files", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def client_for(self, llm) -> TestClient:
        app = FastAPI()
        app.include_router(routes.router)
        patcher = patch.object(routes, "_get_agent_graph", return_value=agent.create_agent_graph(llm))
        patcher.start()
        self.addCleanup(patcher.stop)
        return TestClient(app)

    def test_stream_sends_tokens_then_answer_with_sources(self):
        client = self.client_for(GenericFakeChatModel(messages=iter([AIMessage(content="Phí là 5% [1]")])))
        with patch.object(agent, "retrieve", return_value=[passage("a")]):
            response = client.post("/chat/stream", json={"message": "phí?", "user_id": "an"})

        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual([e["step"] for e in events[:3]], ["understand", "search", "write"])
        self.assertEqual("".join(e["text"] for e in events[3:-1]), "Phí là 5% [1]")
        self.assertGreater(len(events), 5)
        self.assertEqual((events[-1]["type"], events[-1]["response"]), ("done", "Phí là 5% [1]"))
        self.assertEqual(events[-1]["sources"][0]["page"], 3)
        saved = [m.content for m in self.memory.save_short_term_memory.call_args.args[1]]
        self.assertEqual(saved[-2:], ["phí?", "Phí là 5% [1]"])

    def test_weak_evidence_searches_exactly_once_more(self):
        client = self.client_for(GenericFakeChatModel(messages=iter([AIMessage(content="ok")])))
        with patch.object(agent, "retrieve", return_value=[passage("a", 0.01)]), \
                patch.object(agent, "suggest_queries", return_value=["khác"]), \
                patch.object(agent, "retrieve_more", return_value=[passage("b", 0.01)]) as more:
            body = client.post("/chat", json={"message": "phí?", "user_id": "an"}).json()
        more.assert_called_once_with("đầy đủ", ["khác"], "an")
        self.assertEqual(body["sources"][0]["content"], "nội dung b")

    def test_prompt_has_ace_history_and_numbered_passages(self):
        llm = MagicMock()
        llm.invoke.return_value = AIMessage(content="ok")
        with patch.object(agent, "retrieve", return_value=[passage("a")]):
            self.client_for(llm).post("/chat", json={"message": "phí?", "user_id": "an"})
        system, *history, question = llm.invoke.call_args.args[0]
        self.assertIsInstance(system, SystemMessage)
        self.assertIn("quy tắc ACE", system.content)
        self.assertIn("{ngắn}", system.content)
        self.assertTrue(system.content.startswith(agent.LANGGRAPH_AGENT_PROMPT_SYSTEM))
        self.assertEqual([m.content for m in history], ["câu cũ", "trả lời cũ"])
        self.assertIn("[1] (Hợp đồng | tài liệu hệ thống | trang 3)", question.content)
        self.assertTrue(question.content.endswith("Câu hỏi: phí?"))

    def test_prompt_points_to_the_requested_document(self):
        llm = MagicMock()
        llm.invoke.return_value = AIMessage(content="ok")
        documents = [{**passage("a"), "is_requested": True}, passage("b")]
        with patch.object(agent, "retrieve", return_value=documents):
            self.client_for(llm).post("/chat", json={"message": "tóm tắt tài liệu này", "user_id": "an"})
        prompt = llm.invoke.call_args.args[0][-1].content
        self.assertIn("[1] (Hợp đồng | tài liệu hệ thống | TÀI LIỆU ĐANG ĐƯỢC HỎI | trang 3)", prompt)
        self.assertIn("[2] (Hợp đồng | tài liệu hệ thống | trang 3)", prompt)
        self.assertIn(agent.REQUESTED_DOCUMENT_RULE, prompt)

    def test_calculated_result_is_the_first_source_and_other_users_tables_are_ignored(self):
        def table_file(source: str) -> dict:
            return {"source_file": source, "names": [f"{source}.xlsx"], "filename": f"{source}.xlsx",
                    "is_own": True, "is_user_document": True, "uploaded_at": None}

        llm = MagicMock()
        llm.invoke.return_value = AIMessage(content="ok [1]")
        hits = [{**passage("a"), "source_file": "mine"}, {**passage("b"), "source_file": "stranger"}]
        exact = {"title": "mine.xlsx", "content": "Tổng: 30", "is_user_document": True, "is_exact": True}
        with patch.object(agent, "list_readable_files", return_value=[table_file("mine")]), \
                patch.object(agent, "retrieve", return_value=hits), \
                patch.object(agent, "build_context", return_value=[passage("a")]), \
                patch.object(agent, "calculate_on_tables", return_value=[exact]) as calculate:
            body = self.client_for(llm).post("/chat", json={"message": "tổng?", "user_id": "an"}).json()
        self.assertEqual([file["source_file"] for file in calculate.call_args.args[1]], ["mine"])
        prompt = llm.invoke.call_args.args[0][-1].content
        self.assertIn("[1] (mine.xlsx | tài liệu người dùng | KẾT QUẢ CHÍNH XÁC)\nTổng: 30", prompt)
        self.assertIn(agent.TABLE_RULE, prompt)
        self.assertEqual(body["sources"][0]["content"], "Tổng: 30")

    def test_unfinished_rule_only_with_an_unfinished_calculation(self):
        for unfinished in (True, False):
            state = {"input": "tổng?", "user_id": "an", "documents": [{**passage("a"), "is_unfinished": unfinished}]}
            prompt = agent.build_answer_messages(state, "")[-1].content
            self.assertEqual(agent.UNFINISHED_RULE in prompt, unfinished)

    def test_only_cited_sources_are_returned(self):
        client = self.client_for(GenericFakeChatModel(messages=iter([AIMessage(content="Có [7] và [2], xem [99]")])))
        with patch.object(agent, "retrieve", return_value=[passage(str(i)) for i in range(1, 9)]):
            body = client.post("/chat", json={"message": "phí?", "user_id": "an"}).json()
        self.assertEqual([(s["number"], s["content"]) for s in body["sources"]], [(2, "nội dung 2"), (7, "nội dung 7")])

    def test_llm_failure_is_an_error_not_an_answer(self):
        llm = MagicMock()
        llm.invoke.side_effect = RuntimeError("secret detail")
        client = self.client_for(llm)
        with patch.object(agent, "retrieve", return_value=[passage("a")]):
            plain = client.post("/chat", json={"message": "phí?", "user_id": "an"})
            stream = client.post("/chat/stream", json={"message": "phí?", "user_id": "an"})
        self.assertEqual(plain.status_code, 500)
        self.assertEqual(json.loads(stream.text.splitlines()[-1])["type"], "error")
        self.assertNotIn("secret detail", plain.text + stream.text)
        self.memory.save_short_term_memory.assert_not_called()


class ProxyTests(SimpleTestCase):
    def call(self, method: str, path: str, user, body: dict | None = None):
        request = RequestFactory().generic(
            method, f"/chat/{path}?user_id=victim", json.dumps(body) if body else "", content_type="application/json"
        )
        upstream = MagicMock(status_code=200, content=b"{}", headers={"content-type": "application/json"})
        with patch.object(views, "get_current_user", return_value=user), \
                patch.object(views.requests, "request", return_value=upstream) as send:
            return views.proxy_to_flask(request, path), send

    def test_identity_comes_from_the_session(self):
        user = SimpleNamespace(username="an")
        response, send = self.call("POST", "chat", user, {"message": "hi", "user_id": "victim"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(send.call_args.kwargs["data"])["user_id"], "an")
        self.assertEqual(send.call_args.kwargs["params"]["user_id"], "an")

    def test_rejects_anonymous_and_other_users_memory(self):
        response, send = self.call("POST", "chat", None, {"message": "hi"})
        self.assertEqual(response.status_code, 401)
        send.assert_not_called()
        for path in ("memory/victim", "memory/an/../victim", "/memory/victim", "chat/../memory/victim", "preferences/victim"):
            response, send = self.call("GET", path, SimpleNamespace(username="an"))
            self.assertEqual(response.status_code, 403, path)
            send.assert_not_called()


class TableQueryTests(SimpleTestCase):
    def table(self, text: str) -> tables.Table:
        return tables.load_tables("a.csv", text.encode())[0]

    def run_on(self, table: tables.Table, **query) -> str:
        return tables.run_query(table, tables.TableQuery.model_validate({"table": "T1", **query}))

    def test_filters_groups_and_skips_total_rows(self):
        table = self.table(
            "Khu vực;Cửa hàng;Tháng;Doanh thu\nHà Nội;Cầu Giấy;8;1.250.000\nHà Nội;Đống Đa;9;750.000\n"
            "Huế;Tổng đài Huế;9;3.000.000\nHuế;Phú Hội;9;\nTổng cộng;;;5.000.000\n"
        )
        hanoi = {"column": "khu vực", "operator": "=", "value": "hà nội"}
        total = self.run_on(table, operation="sum", column="Doanh thu", filters=[hanoi])
        self.assertIn("Tổng Doanh thu: 2.000.000", total)
        self.assertIn("toàn bộ 4 dòng", total)
        self.assertIn("Có 2 dòng khớp", total)
        self.assertIn("Đã bỏ 1 dòng tổng", total)
        september = {"column": "Tháng", "operator": ">=", "value": "9"}
        self.assertIn(": 750.000", self.run_on(table, operation="sum", column="Doanh thu", filters=[hanoi, september]))

        grouped = self.run_on(table, operation="sum", column="Doanh thu", group_by="Khu vực")
        self.assertLess(grouped.index("Huế: 3.000.000"), grouped.index("Hà Nội: 2.000.000"))
        self.assertIn("Bỏ qua 1 ô trống", grouped)
        self.assertIn("Cửa hàng: Tổng đài Huế", self.run_on(table, operation="max", column="Doanh thu"))
        self.assertIn("khác nhau Khu vực: 2", self.run_on(table, operation="count_distinct", column="Khu vực"))

    def test_impossible_queries_are_refused_or_say_so(self):
        table = self.table("Tên,Giá\nA,10\nB,20\n")
        for query in ({"operation": "sum", "column": "Tên"}, {"operation": "sum", "column": "Không có"}):
            self.assertRaises(tables.TableQueryError, self.run_on, table, **query)
        nothing = [{"column": "Tên", "operator": "=", "value": "C"}]
        self.assertIn("Không có dòng nào", self.run_on(table, operation="sum", column="Giá", filters=nothing))

    def test_numbers_written_as_text(self):
        for texts, expected in (
            (["1.250", "12.500.000 đ"], [1250, 12500000]), (["1.250,5", "3"], [1250.5, 3]),
            (["1,250.5", "2,000"], [1250.5, 2000]), (["1.250", "2.5"], [1.25, 2.5]), (["0.125"], [0.125]),
            (["12,5%", "N/A", "30/09/2026", "30.09.2026", ""], [0.125, None, None, None, None]),
        ):
            self.assertEqual(tables._parse_numbers(texts), expected, texts)

    def test_excel_values_percents_dates_and_merged_labels(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        for row in (["BÁO CÁO"], ["Khu vực", "Tăng", "Ngày"], ["Hà Nội", 0.1, datetime(2026, 8, 31)],
                    [None, 0.15, datetime(2026, 9, 1)], ["Huế", 0, datetime(2026, 9, 30)]):
            sheet.append(row)
        sheet.merge_cells("A3:A4")
        for row in (3, 4, 5):
            sheet.cell(row, 2).number_format = "0%"
        buffer = BytesIO()
        workbook.save(buffer)
        table, = tables.load_tables("a.xlsx", buffer.getvalue())

        hanoi = [{"column": "Khu vực", "operator": "=", "value": "Hà Nội"}]
        self.assertIn("Trung bình Tăng: 12,5%", self.run_on(table, operation="avg", column="Tăng", filters=hanoi))
        september = [{"column": "Ngày", "operator": ">=", "value": "2026-09"}]
        self.assertIn("Số dòng: 2", self.run_on(table, operation="count", column="Ngày", filters=september))


class ToolTests(SimpleTestCase):
    def file(self, name: str, own: bool = True) -> dict:
        return {"source_file": name, "names": [name], "filename": name, "is_own": own, "is_user_document": own,
                "uploaded_at": datetime(2026, 9, 30)}

    def test_list_documents_only_when_asked(self):
        files = [self.file("Hợp đồng.pdf"), self.file("Nội quy.docx", own=False)]
        for question in ("Tôi đã tải lên những tài liệu nào?", "Liệt kê các file của tôi", "How many documents do I have?"):
            self.assertIn("Hợp đồng.pdf | của người dùng | tải lên 30/09/2026",
                          tools.list_documents(question, files)[0]["content"], question)
        for question in ("Tóm tắt tài liệu này", "Phí trong hợp đồng là bao nhiêu?"):
            self.assertEqual(tools.list_documents(question, files), [], question)

    def calculate(self, *answers) -> tuple[list[dict], MagicMock]:
        """Ask for a calculation on a small table, with the given LLM answers in turn."""
        tools._load_file_tables.cache_clear()
        self.addCleanup(tools._load_file_tables.cache_clear)
        with patch.object(tools, "read_file", return_value="Tên,Giá\nA,10\nB,20\n".encode()), \
                patch.object(tools, "_request_llm_proxy", side_effect=answers) as llm:
            return tools.calculate_on_tables("Tổng giá?", [self.file("gia.csv")]), llm

    def call(self, **query) -> dict:
        arguments = json.dumps({"table": "T1", "operation": "sum", "column": "Giá", **query})
        return {"tool_calls": [{"id": "1", "function": {"name": "query_table", "arguments": arguments}}]}

    def test_the_llm_sees_its_mistake_and_only_the_corrected_result_is_a_source(self):
        results, llm = self.calculate(self.call(table="T9"), self.call(column="Gia"), self.call(), {"content": "XONG"})
        self.assertEqual([(r["title"], r["is_exact"]) for r in results], [("gia.csv", True)])
        self.assertIn("Tổng Giá: 30", results[0]["content"])
        told = [m["content"] for m in llm.call_args.args[0] if m["role"] == "tool"]
        self.assertIn("T1", told[0])
        self.assertIn("Tên, Giá", told[1])
        self.assertIn("Tổng Giá: 30", told[2])

    def test_unfinished_calculations_are_reported(self):
        results, llm = self.calculate(*[self.call()] * 10)
        self.assertEqual(llm.call_count, tools.MAX_TABLE_ROUNDS)
        self.assertIn("Tổng Giá: 30", results[0]["content"])
        self.assertIn("hết 4 lượt", results[1]["content"])
        results, _ = self.calculate(self.call(), tools.requests.ConnectionError())
        self.assertIn("Tổng Giá: 30", results[0]["content"])
        self.assertIn("mất kết nối", results[1]["content"])
        results, _ = self.calculate(self.call(), self.call(column="Sai"), {"content": "XONG"})
        self.assertIn("không có cột 'Sai'", results[1]["content"])
        self.assertEqual(self.calculate(tools.requests.ConnectionError())[0], [])

    def test_no_llm_call_without_tables(self):
        with patch.object(tools, "_request_llm_proxy") as llm:
            self.assertEqual(tools.calculate_on_tables("Tổng giá?", []), [])
        llm.assert_not_called()


class FakeRedis:
    """The few commands MemoryManager needs, without expiry."""

    def __init__(self):
        self.data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set(self, key: str, value: str, nx: bool, ex: int) -> None:
        if not (nx and key in self.data):
            self.data[key] = value

    def setex(self, key: str, ttl: int, value: str) -> None:
        self.data[key] = value

    def expire(self, key: str, ttl: int) -> None:
        pass

    def delete(self, *keys: str) -> None:
        for key in keys:
            self.data.pop(key, None)


class RollingSummaryTests(SimpleTestCase):
    def setUp(self):
        self.memory = memory.MemoryManager(FakeRedis())

    def summarize(self, answer: str, during=lambda: None) -> str:
        """Summarize a conversation; return the prompt the LLM received."""
        self.memory.save_short_term_memory("an", [HumanMessage(content="hỏi"), AIMessage(content="đáp 5% [1][2].")] * 2)

        def reply(prompt: str, **_) -> str:
            during()
            return answer

        with patch.object(tools, "_call_llm_proxy", side_effect=reply) as llm:
            agent.summarize_history(self.memory, "an")
        return llm.call_args.args[0]

    def summaries(self) -> list[str]:
        return [item["summary"] for item in self.memory.get_conversation_summaries("an")]

    def test_one_summary_per_conversation_is_updated(self):
        first_prompt = self.summarize("bản tóm tắt 1")
        self.assertNotIn("PHẦN TRƯỚC", first_prompt)
        self.assertIn("Trợ lý: đáp 5%.\n", first_prompt)
        self.assertIn("bản tóm tắt 1", self.summarize("bản tóm tắt 2"))
        self.assertEqual(self.summaries(), ["bản tóm tắt 2"])

        self.memory.clear_short_term_memory("an")
        self.assertNotIn("bản tóm tắt 2", self.summarize("bản tóm tắt 3"))
        self.assertEqual(self.summaries(), ["bản tóm tắt 2", "bản tóm tắt 3"])

    def test_new_chat_during_the_summary_does_not_inherit_it(self):
        self.summarize("cuộc trò chuyện cũ", during=lambda: self.memory.clear_short_term_memory("an"))
        state = {"conversation_summaries": self.memory.get_conversation_summaries("an"),
                 "conversation_id": self.memory.get_conversation_id("an")}
        self.assertEqual(agent.current_summary(state), "")

    def test_prompt_separates_this_conversation_from_earlier_ones(self):
        state = {"input": "phí?", "user_id": "an", "conversation_id": "now", "conversation_summaries": [
            {"conversation_id": "old", "summary": "chuyện cũ"}, {"conversation_id": "now", "summary": "chuyện này"}]}
        system = agent.build_answer_messages(state, "")[0].content
        self.assertIn("=== PREVIOUS CONVERSATIONS ===\nchuyện cũ", system)
        self.assertIn("=== EARLIER IN THIS CONVERSATION ===\nchuyện này", system)

    def test_long_summary_is_shortened(self):
        long = "từ " * (tools.MAX_SUMMARY_WORDS + 1)
        with patch.object(tools, "_call_llm_proxy", side_effect=[long, "ngắn"]) as llm:
            self.assertEqual(tools.summarize_conversation.invoke({"messages": ["a"]}), "ngắn")
        self.assertEqual(llm.call_count, 2)
