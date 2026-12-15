AP-0086 | Building an Intelligent PDF Intake & OCR Routing System

Most document-processing pipelines treat every PDF page as an image, running expensive OCR even on pages that already contain extractable digital text.

The result? Unnecessary GPU consumption, slower processing and potential API timeouts when large batches arrive.

I built AP-0086, an asynchronous and fault-tolerant PDF intake and intelligent page-routing service designed to process documents efficiently while minimising unnecessary OCR computation.

### How It Works

1. Asynchronous Document Intake
- FastAPI-based uploads with HTTP 202 Accepted.
- Bearer token authentication and SHA-256 deduplication.
- Redis-based admission control.
- MinIO/S3 storage with PostgreSQL tracking and transactional outbox events.

2. Intelligent Four-Way Page Routing using PyMuPDF
Each PDF page is classified based on its content:
- DIGITAL: Extracts existing text using CPU, avoiding GPU usage.
- SCANNED: Renders pages and routes them to OCR workers.
- BLANK: Skips unnecessary processing.
- UNCERTAIN: Uses a hybrid CPU extraction + OCR approach to preserve potentially recoverable content.

3. Fault-Tolerant Processing Architecture
- PostgreSQL as the source of truth.
- Redis-backed task coordination and lease reconciliation.
- Isolated GPU workers with no direct database access.
- Short-lived, presigned URLs for secure page-image retrieval.

4. Interactive Routing Studio
- Side-by-side PDF previews.
- Page-level routing visibility.
- TXT and JSON exports.
- Optional SSRF-protected webhook callbacks.

### Verified Results
- 100% page-routing accuracy on a 16-page synthetic mixed-document dataset.
- 0.92% Character Error Rate (CER) on the same test dataset.
- 35 unit tests and 7 live end-to-end integration tests passing.
- PostgreSQL backup and clean-database restoration verified.
- CUDA worker bootstrap script available for deployment on a compatible GPU host.

### What I Explored
This project gave me practical exposure to asynchronous backend systems, intelligent document processing, distributed task coordination, GPU resource management, database reliability and secure service architecture.

Explore the architecture, implementation and benchmarks:

GitHub: https://github.com/YSawant772005/Scanned-Document-Intake-OCR-Routing-Service

#Python #FastAPI #PostgreSQL #Redis #OCR #PaddleOCR #PyMuPDF #BackendEngineering #SystemDesign #DistributedSystems #OpenSource
