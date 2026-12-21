# StudyPilot

## Problem statement
Students often manage study tasks and schedules across disconnected tools. StudyPilot aims to provide a conversational productivity assistant through WhatsApp.

## Objectives
Build a maintainable, code-based student productivity agent and learn the software development workflow.

## Proposed features
Study planning, task management, reminders, and conversational assistance.

## Planned technology stack
FastAPI, Gemini, LangGraph, MongoDB, WhatsApp Cloud API, Trello, and a persistent scheduling mechanism.

## Current development status
Phase 1: minimal FastAPI backend with root and health endpoints, environment settings, and automated tests.

StudyPilot is an academic project exploring how an AI assistant can help students organize their productivity. WhatsApp platform eligibility and message template restrictions are deployment considerations; approval must not be assumed.

## Local development (Windows PowerShell)

From the project directory, create a virtual environment if `.venv` does not exist and activate it:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Install the pinned dependencies:

```powershell
python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env` if you want to customize the application metadata. Defaults work without a `.env` file or external API keys.

Start the development server:

```powershell
python -m uvicorn app.main:app --reload
```

The root endpoint is `http://127.0.0.1:8000/`, the health endpoint is `http://127.0.0.1:8000/health`, and interactive Swagger documentation is at `http://127.0.0.1:8000/docs` (OpenAPI JSON: `/openapi.json`). Stop the server with `Ctrl+C`.

Run the automated tests from the project directory:

```powershell
python -m pytest
```
