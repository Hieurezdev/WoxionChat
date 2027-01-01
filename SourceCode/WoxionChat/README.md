# WoxionChat – AI-Powered Enterprise Chatbot Platform  
![WoxionChat](static/images/logo.png)

## Overview

**WoxionChat** is an enterprise-grade AI chatbot platform built using Django and Python. It empowers organizations to deliver intelligent, multimodal conversational experiences across websites, support systems, and internal knowledge bases by leveraging Retrieval-Augmented Generation (RAG), OCR, and voice technologies.

Designed to be modular, extensible, and developer-friendly, WoxionChat provides a complete infrastructure to deploy real-time, context-aware, AI-driven assistants.

---

## 🚀 Key Capabilities

### 🤖 Conversational AI Engine  
Generate human-like responses based on input queries using semantic understanding and knowledge integration.

### 🧠 Semantic Chunking  
Advanced text segmentation engine that prepares long documents for retrieval and contextual understanding.

### 📚 Agentic RAG (Retrieval-Augmented Generation)  
Combines generative AI with vector-based document retrieval, enabling responses grounded in custom knowledge sources.

### 💬 Support Automation  
Pre-built chatbot module for customer service with FAQ matching and escalation support.

### 👁️ Document Intelligence (OCR)  
Extracts textual data from uploaded images or PDFs using integrated Optical Character Recognition.

### 🔊 Text-to-Speech (TTS)  
Supports spoken responses using natural voice synthesis engines.

### 👥 User & Auth Management  
Comprehensive user system with registration, login, roles, and permissions using Django Auth and REST framework.

### ⚡ Real-time Communication  
Integrated WebSocket layer (via Django Channels and Redis) for live chat interactions.

---

## ⚙️ Technology Stack

| Layer         | Technologies                                      |
|---------------|--------------------------------------------------|
| Backend       | Python 3.x, Django 5.2+                           |
| AI Integration| LangChain, Google Generative AI, LangGraph       |
| Realtime      | Django Channels, Redis                            |
| OCR/TTS       | Tesseract, gTTS/PyTTSx3 (or cloud APIs)           |
| Database      | SQLite3 (Dev), MongoDB (Production supported)     |
| API Layer     | Django REST Framework, WebSocket APIs             |
| Frontend      | HTML, CSS, JavaScript (Django templates)          |

---

## 📁 Project Structure

```
Bot_LOCAL/
├── WoxionChat/          # Core Django project
├── SupportChatbot/      # Customer support bot module
├── agenticRAG/          # Retrieval-Augmented Generation engine
├── OCRfeature/          # OCR integration
├── SemanticChunking/    # NLP text processing
├── accounts/            # User authentication and roles
├── templates/           # HTML frontend templates
├── static/              # Static files (CSS, JS, images)
└── requirements.txt     # Project dependencies
```

---

## 🛠️ Setup Instructions

### 1. Clone the Repository

```bash
git clone <your-repository-url>
cd Bot_LOCAL
```

### 2. Create a Virtual Environment

```bash
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS/Linux
source .venv/bin/activate
```

### 3. Install Python Dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure Environment Variables

```bash
cp .env.example .env
# Then manually edit `.env` with your API keys and settings
```

Django does not start without these two:

- `DJANGO_SECRET_KEY`: a random value, e.g. `python -c "import secrets; print(secrets.token_urlsafe(50))"`
- `MONGODB_ATLAS_URI`: the MongoDB connection string

`DJANGO_DEBUG=true` shows full error pages and serves CSS from `runserver`; use it on your own machine only
(`run_dev.py` sets it). On a server, set `DJANGO_ALLOWED_HOSTS` to its host names, separated by commas.

`PROXY_API_KEY` is the key of the LLM proxy. Chat and reading scanned files fail without it.

The agenticRAG service (port 5002) trusts the `user_id` it is sent. Never open this port to other machines.

`MONGODB_ATLAS_DB` must be set. Django stores the document chunks in this database and the
agenticRAG service searches it. The Atlas Search indexes below must exist in the same database:

| Collection | Vector index | Text index |
|---|---|---|
| `user_documents_chunking` | `vector_search_on_users` (filter field `uploader_username`) | `text_search_on_users` |
| `admin_documents_chunking` | `vector_search_admin` | `text_search_admin` (field `content`) |

`RERANKER_MODEL` selects the reranker (default `BAAI/bge-reranker-v2-m3`, downloaded on first use).
Set it to an empty value to turn reranking off.

### 5. Initialize Database

```bash
python manage.py migrate
python manage.py createsuperuser  # Optional: for admin access
```

### 6. Launch Development Server

```bash
python manage.py runserver
```

Then access: [http://127.0.0.1:8000/](http://127.0.0.1:8000/)

---

## 🔧 Functional Modules

- **Web Chat UI**: Available on root path for human-AI interaction  
- **Admin Dashboard**: Access via `/admin/` for user & content management  
- **REST API**: For programmatic integrations  
- **WebSocket API**: For real-time chat functionality  
- **Document Upload**: OCR feature accessible through web UI  
- **Voice Mode**: Text-to-speech enabled response on demand

---

## 🔎 Document Question Answering

1. **Upload:** any supported file → Markdown (`OCRfeature/extractors.py`): Office files, HTML, CSV and
   text are read locally, PDF and images by the vision LLM (PDF over 200 pages by Mistral OCR) → chunks that follow headings, tables and pages → BGE-M3 embeddings.
2. **Question:** one LLM call turns a follow-up into a standalone question (skipped without history).
3. **Search:** vector and keyword search on user and admin documents, merged by rank, then reranked
   to the 10 best passages. Weak results trigger one more search with other phrasings.
   Each passage is sent with the ones before and after it. A document of up to about 20 pages is
   sent whole when the question names it, or says "this document" (the latest upload).
   The limits are constants in `agenticRAG/retrieval.py`; lower them for an LLM with a small context.
   Questions about figures in an Excel or CSV file are computed by `agenticRAG/tables.py`: the LLM only
   picks the column, filters and operation, in up to 4 steps that can build on each other. Questions about "my documents" get the real file list.
   After every 8 turns the conversation summary is updated from the previous one, so facts older than
   the last 10 turns stay known. It ends with the conversation ("New chat", or 1 hour without a message).
4. **Answer:** streamed by `POST /chat/chat/stream` after the steps being run, with `[n]` citations and the cited passages as `sources`.

Rebuild the chunks of all stored documents after a chunking change:

```bash
python manage.py reindex_documents
```

Measure retrieval quality on your own questions (format described in the script):

```bash
python -m testing.evaluate_retrieval questions.jsonl
```

---

## 🧑‍💻 Contribution Guide

We welcome contributions from the open-source community.

1. Fork the repo  
2. Create a feature branch  
   ```bash
   git checkout -b feature/your-feature
   ```
3. Commit your changes  
   ```bash
   git commit -m 'Add new feature'
   ```
4. Push to your fork  
   ```bash
   git push origin feature/your-feature
   ```
5. Submit a Pull Request

---

## 📄 License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.

---

## 📬 Contact

For support, business inquiries, or partnerships:

- **Email**: [Your Email]
- **GitHub**: [Your GitHub Profile]
- **LinkedIn**: [Your LinkedIn Profile]

---

## 🙏 Acknowledgments

We extend our deepest gratitude to the global open-source community and to the brilliant developers behind the libraries, frameworks, and tools that make this project not only possible but powerful. Your commitment to sharing knowledge, writing elegant code, and solving hard problems has laid the foundation upon which WoxionChat is built. 
