import json
import os
import re
import time
import base64
import random
import requests
from typing import List, Dict, Any
from dotenv import load_dotenv

load_dotenv()

from services.db import add_token_usage

# Anchor to project root for additional project details
_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_DETAILS_FILE = os.path.join(os.path.dirname(_DIR), "project_resume_details.md")

def _load_project_details() -> str:
    """Load additional project details (e.g. 7-agent LangGraph RAG platform) if available."""
    if os.path.exists(_PROJECT_DETAILS_FILE):
        try:
            with open(_PROJECT_DETAILS_FILE, "r", encoding="utf-8") as f:
                content = f.read()
                return content[:4000]
        except Exception:
            pass
    return ""



class EmailDraftResponse:
    """Container for the LLM's structured email draft."""
    def __init__(self, hiring_manager_name, company_name, subject, body):
        self.hiring_manager_name = hiring_manager_name
        self.company_name = company_name
        self.subject = subject
        self.body = body


class ExtractedInfo:
    """Container for auto-extracted job info from JD or poster."""
    def __init__(self, email="", job_title="", company_name="", job_description=""):
        self.email = email
        self.job_title = job_title
        self.company_name = company_name
        self.job_description = job_description


def _strip_markdown_fences(text: str) -> str:
    """Gemini sometimes wraps JSON in ```json ... ``` fences. Strip them."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```\w*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)
    return text.strip()


def _get_api_key() -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip('" ')
    if not api_key:
        raise ValueError("GEMINI_API_KEY is missing. Please set it in your .env file.")
    return api_key


def _get_model_name() -> str:
    return os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip('" ')


def _get_model_candidates() -> List[str]:
    """Return primary model followed by reliable fallbacks for 503/429 resilience."""
    primary = _get_model_name()
    fallbacks = ["gemini-2.5-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-flash-latest"]
    models = [primary]
    for m in fallbacks:
        if m not in models:
            models.append(m)
    return models


def _detect_image_mime_type(image_bytes: bytes) -> str:
    """Detect image MIME type from magic bytes."""
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"GIF87a") or image_bytes.startswith(b"GIF89a"):
        return "image/gif"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _extract_candidate_text(data: Dict[str, Any]) -> str:
    """Safely extract text from Gemini response payload."""
    candidates = data.get("candidates") or []
    if not candidates:
        block_reason = data.get("promptFeedback", {}).get("blockReason", "No candidates returned")
        raise ValueError(f"Gemini returned no response ({block_reason}).")
    parts = candidates[0].get("content", {}).get("parts") or []
    texts = [p["text"] for p in parts if isinstance(p, dict) and "text" in p]
    if not texts:
        finish_reason = candidates[0].get("finishReason", "UNKNOWN")
        raise ValueError(f"Gemini returned empty content (finishReason: {finish_reason}).")
    return _strip_markdown_fences("\n".join(texts))


def _parse_json_dict(raw_text: str) -> Dict[str, Any]:
    """Parse JSON safely, unwrapping a single-element list if Gemini returns one."""
    parsed = json.loads(raw_text)
    if isinstance(parsed, list):
        parsed = parsed[0] if parsed and isinstance(parsed[0], dict) else {}
    if not isinstance(parsed, dict):
        raise ValueError("Gemini did not return a JSON object.")
    return parsed


def _post_gemini_with_fallback(build_payload_fn, timeout: int = 60) -> str:
    """Execute a Gemini generateContent request with retries and model fallback on 503/429/500."""
    api_key = _get_api_key()
    headers = {"Content-Type": "application/json"}
    last_error = None

    for model in _get_model_candidates():
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = build_payload_fn()

        for attempt in range(2):
            try:
                response = requests.post(url, json=payload, headers=headers, timeout=timeout)
                if response.status_code in (503, 429, 500, 404):
                    last_error = f"{model} ({response.status_code}): {response.text[:200]}"
                    if response.status_code in (404, 503, 429):
                        # Wait briefly once, then fall back to next model on second failure
                        if attempt == 0 and response.status_code != 404:
                            time.sleep(1.5)
                            continue
                        break
                    time.sleep(1.5)
                    continue
                response.raise_for_status()
                data = response.json()
                if "usageMetadata" in data:
                    add_token_usage(data["usageMetadata"].get("totalTokenCount", 0))
                return _extract_candidate_text(data)
            except requests.exceptions.Timeout:
                last_error = f"{model}: Timeout"
                if attempt == 0:
                    time.sleep(1.5)
                    continue
            except requests.exceptions.HTTPError as e:
                last_error = f"{model}: {e} - {e.response.text[:200] if e.response is not None else ''}"
                break

    raise ValueError(f"Gemini API failed across fallback models. Last error: {last_error}")


def call_gemini(prompt: str, json_mode: bool = False, temperature: float = 0.2) -> str:
    """Call Gemini text API with automatic retry and fallback on transient errors."""
    def _build():
        p = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature},
        }
        if json_mode:
            p["generationConfig"]["responseMimeType"] = "application/json"
        return p

    return _post_gemini_with_fallback(_build, timeout=60)


def call_gemini_vision(prompt: str, image_bytes: bytes, json_mode: bool = False, mime_type: str = "") -> str:
    """Call Gemini with an image (multimodal) for poster/flyer analysis."""
    detected_mime = mime_type or _detect_image_mime_type(image_bytes)
    b64_image = base64.b64encode(image_bytes).decode("utf-8")

    def _build():
        p = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": detected_mime, "data": b64_image}},
                ]
            }],
            "generationConfig": {"temperature": 0.1},
        }
        if json_mode:
            p["generationConfig"]["responseMimeType"] = "application/json"
        return p

    return _post_gemini_with_fallback(_build, timeout=90)


def call_gemini_pdf(prompt: str, pdf_bytes: bytes, json_mode: bool = False) -> str:
    """Call Gemini with a PDF for robust text extraction."""
    b64_pdf = base64.b64encode(pdf_bytes).decode("utf-8")

    def _build():
        p = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "application/pdf", "data": b64_pdf}},
                ]
            }],
            "generationConfig": {"temperature": 0.1},
        }
        if json_mode:
            p["generationConfig"]["responseMimeType"] = "application/json"
        return p

    return _post_gemini_with_fallback(_build, timeout=120)


# ══════════════════════════════════════════════════════════════════
# EXTRACTION FUNCTIONS (Auto-fill from JD or Poster)
# ══════════════════════════════════════════════════════════════════

def extract_from_jd(jd_text: str) -> ExtractedInfo:
    """Use Gemini to auto-extract email, job title, company from a JD."""
    prompt = f"""Analyze this job description and extract the following information.

Return ONLY a JSON object with these keys:
- "email": the HR/recruiter email address if present, otherwise empty string ""
- "job_title": the exact job title being advertised
- "company_name": the company name
- "job_description": a 2-3 sentence summary of what the job requires

If any field cannot be found, use an empty string "".

JOB DESCRIPTION:
{jd_text[:4000]}"""

    result = call_gemini(prompt, json_mode=True, temperature=0.1)
    data = _parse_json_dict(result)
    return ExtractedInfo(
        email=data.get("email") or "",
        job_title=data.get("job_title") or "",
        company_name=data.get("company_name") or "",
        job_description=data.get("job_description") or "",
    )


def extract_from_poster(image_bytes: bytes, mime_type: str = "") -> ExtractedInfo:
    """Use Gemini Vision to scan a poster/flyer and extract job details."""
    prompt = """Analyze this job posting image/flyer/advertisement carefully.

Extract ALL of the following information from the image:
- "email": any email address visible in the image (look carefully for HR/recruiter emails)
- "job_title": the job title or position being advertised
- "company_name": the company or organization name
- "job_description": summarize what the job requires in 2-3 sentences

Return ONLY a JSON object with those 4 keys. If any field cannot be found, use an empty string ""."""

    result = call_gemini_vision(prompt, image_bytes, json_mode=True, mime_type=mime_type)
    data = _parse_json_dict(result)
    return ExtractedInfo(
        email=data.get("email") or "",
        job_title=data.get("job_title") or "",
        company_name=data.get("company_name") or "",
        job_description=data.get("job_description") or "",
    )


def extract_leads(file_bytes: bytes, filename: str) -> List[Dict[str, str]]:
    """Extract a list of roles, companies, HR emails, and skills from a raw PDF or Word file using Gemini."""
    prompt = """Analyze the attached document, which contains a list of jobs, roles, or contacts.
Extract all the leads you can find. For each lead, identify:
- "role": The job title or position.
- "company": The name of the company.
- "hr_email": The email address of the HR person, recruiter, or contact provided. If not found, leave as empty string.
- "skills": A comma-separated list of key skills required. If not found, leave as empty string.

Return ONLY a JSON array of objects, e.g. [{"role": "...", "company": "...", "hr_email": "...", "skills": "..."}]. If none found, return [].
"""

    try:
        if filename.endswith(".doc") or filename.endswith(".docx"):
            import io
            import docx
            doc = docx.Document(io.BytesIO(file_bytes))
            text = "\n".join([p.text for p in doc.paragraphs])
            prompt_with_text = prompt + f"\n\nDOCUMENT CONTENT:\n{text[:20000]}"
            result = call_gemini(prompt_with_text, json_mode=True, temperature=0.1)
        else:
            result = call_gemini_pdf(prompt, file_bytes, json_mode=True)
            
        data = json.loads(result)
        if isinstance(data, list):
            return data
        elif isinstance(data, dict) and "leads" in data:
            return data["leads"]
        return []
    except Exception as e:
        print(f"Error extracting leads from document via Gemini: {e}")
        return []

# ══════════════════════════════════════════════════════════════════
# EMAIL GENERATION FUNCTIONS
# ══════════════════════════════════════════════════════════════════

def _pick_cold_email_strategy(target_role: str) -> tuple:
    """Pick varied project pairings, opening styles, and subject styles so cold emails never repeat."""
    role_lower = (target_role or "").lower()

    if any(k in role_lower for k in ["ml", "machine learning", "data scien", "analytics", "forecast", "risk"]):
        pairings = [
            "Pair the PASE energy forecasting project (XGBoost 0.959 R², Dockerized FastAPI + React) with the Credit Risk Modelling system (SMOTE raising Recall from 72% to 94%, tuned via Optuna and tracked in MLflow).",
            "Pair the DataPointer Technologies ML internship (EDA on 10,000+ records, k-fold CV benchmarking) with the Credit Risk Modelling pipeline (Optuna hyperparameter tuning + MLflow experiment tracking).",
            "Pair the PASE time-series forecasting platform (XGBoost/Random Forest, Docker, FastAPI) with the Konkan Railway SQL automation engine (PostgreSQL schema mapping + injection-safe FastAPI).",
        ]
    elif any(k in role_lower for k in ["backend", "python", "software", "sde", "full stack", "fullstack", "api", "sql"]):
        pairings = [
            "Pair the Konkan Railway No-Code SQL Generation Engine (Python, PyPika, PostgreSQL metadata mapping, injection-safe FastAPI) with the Dockerized FastAPI + React backend built for PASE.",
            "Pair the Konkan Railway FastAPI + PostgreSQL SQL engine with the Infosys Springboard backend (FastAPI + Supabase PostgreSQL powering a multi-agent workflow).",
            "Pair the PASE Dockerized FastAPI service (serving ML predictions to a React dashboard) with the Innomatics batch-inference LLM APIs.",
        ]
    else:
        pairings = [
            "Pair the Innomatics Research Labs Agentic AI internship (LangChain/LangGraph RAG workflows, CoT/few-shot prompting, FastAPI batch inference) with the Konkan Railway No-Code SQL Generation Engine (Python, PyPika, PostgreSQL, injection-safe FastAPI).",
            "Pair the Infosys Springboard 7-agent LangGraph + Pinecone RAG platform (FastAPI + Supabase) with the PASE Dockerized energy forecasting system (XGBoost 0.959 R², FastAPI + React).",
            "Pair the Innomatics Agentic AI workflows (RAG + prompt engineering + FastAPI) with the Credit Risk Modelling pipeline (XGBoost, Optuna tuning, MLflow tracking).",
            "Pair the Infosys Springboard multi-agent LangGraph platform with the Konkan Railway automated SQL engine (PostgreSQL + PyPika + FastAPI).",
        ]

    openers = [
        "Open by referencing what the company/team is building (from Company Info if provided) and why you're reaching out about engineering roles.",
        "Open directly as an AI & Data Science engineer based in Pune exploring opportunities with their engineering team.",
        "Open with a concise, natural intro connecting your hands-on Python/AI engineering background to the target role at their company.",
    ]

    subject_styles = [
        f"{target_role or 'AI / ML Engineer'} Inquiry - {{sender_name}}",
        f"{{sender_name}} | {target_role or 'AI & Python Developer'}",
        f"Exploring {target_role or 'AI / ML'} Opportunities at {{company}} - {{sender_name}}",
    ]

    return random.choice(pairings), random.choice(openers), random.choice(subject_styles)


def generate_cold_email(
    resume_text: str, company_info: str, target_role: str,
    sender_name: str, github_url: str, portfolio_url: str, linkedin_url: str = "",
    tone: str = "Natural and conversational builder",
    custom_ask: str = "",
) -> EmailDraftResponse:
    """Generate an authentic, varied, multi-project cold outreach email (zero AI slop)."""
    sender_name = sender_name.strip() if sender_name else "[Your Name]"
    links = []
    if portfolio_url and portfolio_url.strip(): links.append(f"Portfolio: {portfolio_url.strip()}")
    if github_url and github_url.strip(): links.append(f"GitHub: {github_url.strip()}")
    if linkedin_url and linkedin_url.strip(): links.append(f"LinkedIn: {linkedin_url.strip()}")
    links_str = " | ".join(links)

    project_pairing, opener_angle, subject_template = _pick_cold_email_strategy(target_role)
    clean_company = (company_info or "the team").strip()
    suggested_subject = subject_template.format(sender_name=sender_name, company=clean_company[:35])

    custom_ask_section = ""
    if custom_ask and custom_ask.strip():
        custom_ask_section = f"""
USER'S SPECIFIC ASK / CUSTOM INSTRUCTION (CRITICAL - INTEGRATE THIS):
"{custom_ask.strip()}"
Make sure to naturally weave this exact request, availability, or angle into the email body!
"""

    prompt = f"""You are {sender_name}, an AI & Data Science engineer based in Pune, Maharashtra, reaching out directly to someone at {clean_company} about potential {target_role or "AI Engineer"} opportunities.

Write a genuine, high-credibility cold outreach email that feels freshly written by a real developer—NEVER repetitive, NEVER stuck on just one project, and ZERO corporate fluff.

VARIETY & MULTI-PROJECT REQUIREMENT (CRITICAL):
- {opener_angle}
- PROJECT PAIRING TO HIGHLIGHT: {project_pairing}
  You MUST mention BOTH complementary builds/internships from that pairing so the reader sees breadth across multiple real projects—NOT just a single project!
- Keep it crisp and natural: explain what each of the 2 builds actually accomplishes in plain builder terms (no bloated buzzword lists).

TARGET LENGTH & STRUCTURE:
- Length: 85 to 115 words total across 3 clean, well-spaced paragraphs (separated by literal double newlines \\n\\n).
- Paragraph 1 (1-2 sentences): Direct, polite opening. Greet by name if detected (or short brand name if company, e.g. "Hi [Brand] team,"). Mention you are based in Pune and interested in {target_role or "AI / ML"} roles on their team.
- Paragraph 2 (2-3 sentences): Your 2 complementary projects/internships from the pairing above, plus 1 brief, natural note on how you work (e.g. enjoying debugging edge cases, experimenting with new architectures, or shipping reliable backend APIs).
- Paragraph 3 (1 sentence): Short, effortless wrap-up confirming your resume is attached and your GitHub/projects are linked below (DO NOT paste raw URLs in the body). Invite a brief chat if relevant.
{custom_ask_section}
STRICT RULES:
1. LOCATION: State "based in Pune" (never "based in India" generically).
2. GREETING:
   - If recipient's first name is detected: "Hi [First Name],"
   - If only company name is known: "Hi [Brand] team," (clean short brand name, never long legal entity names)
   - NEVER use "Dear Hiring Manager," or "Dear Sir/Madam,".
3. SUBJECT LINE:
   - Use a clear, professional subject line like: "{suggested_subject}"
   - NEVER use "quick note re:" — it looks like vendor sales spam.
4. BANNED CLICHÉS & META INTROS:
   - "My background matches your core stack...", "My skills align with..."
   - "I am writing to express my enthusiastic interest / apply..."
   - "I hope this email finds you well..."
   - "My name is ... and I am reaching out to..."
   - "proven track record", "dynamic environment", "innovative team", "esteemed organization"
   - "leverage my skills", "valuable asset", "spearhead", "testament to", "robust", "state-of-the-art"
   - "available for an interview at your earliest convenience"
5. PUNCTUATION:
   - Never use em-dashes (— or --) or semicolons (;). Use standard commas, periods, and question marks.
6. SIGN-OFF:
   - DO NOT include ANY sign-off, signature, "Best,", "Best regards", or your name at the end of the body. The system appends it automatically.

Candidate Profile & Target:
- Sender Name: {sender_name}
- Target Role: {target_role if target_role else "AI Engineer"}
- Company / Context: {clean_company}
- Tone: {tone}

Return ONLY a JSON object:
- "hiring_manager_name": First name of recipient if detected, else "team"
- "company_name": "{clean_company}"
- "subject": clear, professional subject line
- "body": the 3-paragraph email body text (DO NOT use HTML tags. Use literal \\n\\n for paragraph breaks).

RESUME & BACKGROUND:
{resume_text[:12000]}"""

    result = call_gemini(prompt, json_mode=True, temperature=0.75)
    data = _parse_json_dict(result)
    
    # Programmatically sanitize and append the signature
    body = validate_email_body((data.get("body") or "").strip(), sender_name)
    signature = f"\n\nBest,\n{sender_name}"
    if links_str:
        signature += f"\n{links_str}"
    
    return EmailDraftResponse(
        hiring_manager_name=data.get("hiring_manager_name") or "team",
        company_name=data.get("company_name") or company_info,
        subject=data.get("subject") or suggested_subject,
        body=body + signature,
    )


def generate_jd_email(
    resume_text: str, jd_text: str, job_title: str, company_name: str,
    sender_name: str, github_url: str, portfolio_url: str, linkedin_url: str = "",
    tone: str = "Natural and conversational builder",
    custom_ask: str = "",
) -> EmailDraftResponse:
    """Generate an authentic, substantive application email tailored to a job description (zero AI slop)."""
    sender_name = sender_name.strip() if sender_name else "[Your Name]"
    links = []
    if portfolio_url and portfolio_url.strip(): links.append(f"Portfolio: {portfolio_url.strip()}")
    if github_url and github_url.strip(): links.append(f"GitHub: {github_url.strip()}")
    if linkedin_url and linkedin_url.strip(): links.append(f"LinkedIn: {linkedin_url.strip()}")
    links_str = " | ".join(links)
    project_details = _load_project_details()

    custom_ask_section = ""
    if custom_ask and custom_ask.strip():
        custom_ask_section = f"""
APPLICANT'S SPECIFIC REQUEST / CUSTOM NOTES (CRITICAL - MUST INTEGRATE):
"{custom_ask.strip()}"
Make sure to naturally address or incorporate this instruction/ask in the email!
"""

    prompt = f"""You are {sender_name}, an AI & Data Science graduate based in Pune, Maharashtra, applying directly for the '{job_title}' role at '{company_name}'.

MISSION:
Think like BOTH a technical hiring recruiter/HR and a genuine, capable job-seeking developer.
- HR wants: A subject line matching their exact instructions/role, location clarity (Pune based, immediate joining), concrete proof of matching technical skills, and attached CV.
- The applicant wants: To stand out with real builder depth, authentic enthusiasm (love to learn, explore, problem-solve, collaborate), and ZERO corporate buzzwords.

TARGET LENGTH & STRUCTURE:
- Length: 75 to 95 words total across 3 clean, well-spaced paragraphs (separated by literal double newlines \\n\\n).
- AVOID BEING REPETITIVE OR OVERDONE: Do NOT default to only one project! Pick the **2 most relevant projects/internships** from the resume that match this specific JD, and do NOT cram 7 buzzwords into one sentence or use meta preambles ("My background matches your core stack...").

- Paragraph 1 (1-2 sentences): Direct application intro & location alignment.
  * State clearly that you are applying for the {job_title} opening at {company_name}.
  * LOCATION RULE: The applicant is based in Pune, Maharashtra.
    - If the JD is On-Site/WFO in Pune: State that you are based in Pune and available to join immediately for full-time on-site work.
    - If the JD is Remote (India-wide): State that you are based in Pune and available to join immediately in a full-time remote capacity.
    - NEVER say "I am based in India" generically; always state: "based in Pune".

- Paragraph 2 (2-3 sentences): Grounded multi-project technical match & effortless builder drive:
  * Jump straight into the work—NO meta intro ("My background aligns with your core stack...").
  * Pick the **2 most relevant builds/internships** from the resume matching the JD's actual needs (e.g. Infosys multi-agent LangGraph/Pinecone RAG, Innomatics Agentic AI & CoT prompting, Konkan Railway Python/PyPika SQL generation + FastAPI, PASE XGBoost 0.959 R² + Docker/FastAPI, or Credit Risk Optuna/MLflow).
  * Briefly describe what those 2 builds do, plus 1 crisp, authentic note on what you enjoy building/debugging.

- Paragraph 3 (1 sentence): Short, natural wrap-up. Confirm your resume is attached and note that your GitHub/projects are linked below (DO NOT paste the raw URL in the body since it is already in the signature). Keep it effortless, e.g. "My resume is attached and my GitHub is linked below. Happy to walk through the projects if you'd like to chat."
{custom_ask_section}
STRICT RULES:
1. GREETING:
   - If recruiter/HR first name is visible in the JD (e.g. Tejaswi, Ali): "Hi [First Name],"
   - If company name is known: "Hi [Brand] team," (use short brand name, e.g. "Hi AiBridze team," not "Hi AiBridze Technologies team,")
   - NEVER use "Dear Hiring Manager," or "Dear Sir/Madam,".
2. SUBJECT LINE (CRITICAL - HR FILTERING):
   - Check if the JD explicitly specifies a Subject line format (e.g. "Subject: Application – Python + AI/ML Developer" or "Subject: [Something]").
     * If the JD explicitly provides a Subject line: USE THAT EXACT SUBJECT LINE and append " - {sender_name}"!
       (e.g., if JD says 'Subject: Application – Python + AI/ML Developer', output: 'Application – Python + AI/ML Developer - {sender_name}')
     * If no explicit subject instruction exists in JD:
       Output: "Application: {job_title} - {sender_name}" (append " | Pune" if on-site in Pune).
   - NEVER use "quick note re:" for a formal job application!
3. BANNED PHRASES & META INTROS (INSTANT DISQUALIFICATION):
   - "My background matches your core stack..."
   - "My background directly aligns with..."
   - "My skillset matches your requirements..."
   - "I am writing to express my enthusiastic interest..."
   - "I hope this email finds you well..."
   - "proven track record", "dynamic environment", "innovative team", "esteemed company"
   - "leverage my skills", "valuable asset", "spearhead", "testament to", "robust", "state-of-the-art"
   - "available for an interview at your earliest convenience"
4. PUNCTUATION:
   - Never use em-dashes (— or --) or semicolons (;). Use standard commas, periods, and question marks.
5. SIGN-OFF:
   - DO NOT include ANY sign-off, signature, "Best,", "Best regards", or your name at the end of the body. The system appends it automatically. End the body strictly with the final punctuation mark of your last sentence.

Candidate Profile & Target:
- Sender Name: {sender_name}
- Job Title: {job_title}
- Company: {company_name}
- Location: Pune, Maharashtra
- Tone: {tone}

Return ONLY a JSON object:
- "hiring_manager_name": First name of recruiter/lead if detected in JD, else "team"
- "company_name": "{company_name}"
- "subject": professional, HR-optimized application subject line (adhering strictly to any subject specified in JD)
- "body": the 3-paragraph email body text (DO NOT use HTML tags. Use literal \\n\\n for paragraph breaks).

RESUME & BACKGROUND:
{resume_text[:12000]}

JOB DESCRIPTION:
{jd_text[:5000]}"""

    result = call_gemini(prompt, json_mode=True, temperature=0.65)
    data = _parse_json_dict(result)
    
    # Programmatically sanitize and append the signature
    body = validate_email_body((data.get("body") or "").strip(), sender_name)
    signature = f"\n\nBest,\n{sender_name}"
    if links_str:
        signature += f"\n{links_str}"
    
    return EmailDraftResponse(
        hiring_manager_name=data.get("hiring_manager_name") or "team",
        company_name=data.get("company_name") or company_name,
        subject=data.get("subject") or f"Application: {job_title} - {sender_name}",
        body=body + signature,
    )


def rewrite_email(original_body: str, app_type: str, company: str, resume_text: str, new_angle: str, sender_name: str = "", github_url: str = "", portfolio_url: str = "", linkedin_url: str = "") -> str:
    """Rewrite email with a substantive, authentic builder angle (zero AI slop)."""
    sender_name = sender_name.strip() if sender_name else "[Your Name]"
    links = []
    if portfolio_url and portfolio_url.strip(): links.append(f"Portfolio: {portfolio_url.strip()}")
    if github_url and github_url.strip(): links.append(f"GitHub: {github_url.strip()}")
    if linkedin_url and linkedin_url.strip(): links.append(f"LinkedIn: {linkedin_url.strip()}")
    links_str = " | ".join(links)
    project_details = _load_project_details()
    
    if new_angle:
        angle_instruction = f"The user requested this specific focus/angle: '{new_angle}'. Ensure this is prominently highlighted."
    else:
        angle_instruction = "Make it sound like an authentic builder sharing concrete implementation details."

    prompt = f"""You are {sender_name}. Rewrite this outreach email to {company}.
Angle: {angle_instruction}

TARGET LENGTH & STRUCTURE:
- Length: 65 to 95 words total across 3 short, clean paragraphs (separated by literal double newlines \\n\\n).
- Paragraph 1 (1 sentence): Natural intro acknowledging the role and team at {company}.
- Paragraph 2 (2-3 sentences): Grounded technical meat. Describe real implementation details (e.g. LangGraph 7-agent pipeline with Pinecone RAG and FastAPI, or XGBoost time-series forecasting at 0.959 R²). Explain what it actually does and how you built it.
- Paragraph 3 (1-2 sentences): Mention your CV is attached, and offer a low-friction next step (GitHub repo link or a quick demo walkthrough).

STRICT RULES:
- Never use em-dashes (— or --) or semicolons (;). Use standard commas, periods, and question marks.
- BANNED: "wanted to reach out", "I hope this email finds you well", "proven track record", "dynamic environment", "leverage my skills", "valuable asset", "esteemed company", "available for an interview at your earliest convenience".
- Do NOT write hollow, clipped 2-sentence telegrams. Give real technical substance.
- Start with "Hi [Name]," or "Hi {company} team," (NEVER "Dear Hiring Manager,").
- CRITICAL: DO NOT include ANY sign-off, signature, "Best,", "Best regards", your name, or links at the end. The system appends it automatically. End strictly with the final sentence's punctuation.

Resume Context:
{resume_text[:12000]}
{f"\nProject Details:\n{project_details}" if project_details else ""}

Original Email:
{original_body}

Return ONLY the rewritten email body text. No subject line. No explanations."""

    result_body = call_gemini(prompt, json_mode=False, temperature=0.6).strip()
    result_body = validate_email_body(result_body, sender_name)

    if sender_name:
        signature = f"\n\nBest,\n{sender_name}"
        if links_str:
            signature += f"\n{links_str}"
    elif links_str:
        signature = f"\n\n{links_str}"
    else:
        signature = ""

    return result_body + signature


def generate_follow_up(
    original_body: str, company: str, hr_name: str,
    app_type: str = "Cold Email", role: str = "",
    sender_name: str = "", github_url: str = "", portfolio_url: str = "", linkedin_url: str = ""
) -> str:
    """Generate a quick, polite, natural follow-up email differentiated by outreach type."""
    sender_name = sender_name.strip() if sender_name else "[Your Name]"
    links = []
    if portfolio_url and portfolio_url.strip(): links.append(f"Portfolio: {portfolio_url.strip()}")
    if github_url and github_url.strip(): links.append(f"GitHub: {github_url.strip()}")
    if linkedin_url and linkedin_url.strip(): links.append(f"LinkedIn: {linkedin_url.strip()}")
    links_str = " | ".join(links)

    clean_hr = hr_name.strip() if hr_name and hr_name.lower() not in ["hiring manager", "unknown", "none", "team"] else ""
    greeting = f"Hi {clean_hr}," if clean_hr else (f"Hi {company} team," if company else "Hi there,")

    if app_type == "Cold Email":
        prompt = f"""Write a short, humble, highly human 2-sentence cold outreach bump.
Context: I ({sender_name}) previously cold-emailed {clean_hr or company} about engineering work.
My original email: {original_body[:500]}

STRICT RULES FOR COLD OUTREACH BUMPS:
- NEVER say "following up on my previous email", "per my email", "did you get a chance to see", "touching base", or "circling back".
- NEVER mention "application" or "applying" (this was cold outreach, not a formal job board application).
- Total length: strictly 20-35 words (2 short sentences).
- Start with "{greeting}"
- Acknowledge their busy inbox with empathy and give them a zero-pressure out:
  (e.g., "Quick bump in case this got buried, know your inbox is super busy. No worries if you're not looking right now, but happy to share a quick 2-min demo if you're curious.")
- NEVER use em-dashes (— or --) or semicolons (;).
- CRITICAL: DO NOT include ANY sign-off, signature, "Best", "Best regards", your name, or any links/URLs at the end. The system appends it automatically. End strictly with the final sentence's punctuation.

Return ONLY the follow-up body text."""
    else:
        prompt = f"""Write a short, polite, highly human 2-sentence application status check.
Context: I ({sender_name}) previously applied for the {role or 'engineering'} role at {company}.
My original email: {original_body[:500]}

STRICT RULES FOR APPLICATION CHECK-INS:
- Start with "{greeting}"
- Keep it natural, polite, and brief (25-35 words max).
- Check in on the open role with zero entitlement:
  (e.g., "Quick check-in on the {role or 'engineering'} role at {company}. Just wanted to see if the team is still reviewing profiles. Happy to share a quick demo of my recent projects if helpful.")
- NEVER use em-dashes (— or --) or semicolons (;).
- NEVER use "I hope this email finds you well" or "In reference to my previous correspondence".
- CRITICAL: DO NOT include ANY sign-off, signature, "Best", "Best regards", your name, or any links/URLs at the end. The system appends it automatically. End strictly with the final sentence's punctuation.

Return ONLY the follow-up body text."""

    result_body = call_gemini(prompt, json_mode=False, temperature=0.7).strip()
    result_body = validate_email_body(result_body, sender_name)

    if sender_name:
        signature = f"\n\nBest,\n{sender_name}"
        if links_str:
            signature += f"\n{links_str}"
    elif links_str:
        signature = f"\n\n{links_str}"
    else:
        signature = ""

    return result_body + signature


def generate_hr_reply(hr_message: str, user_instructions: str, previous_email_body: str, company: str, resume_text: str, sender_name: str = "", github_url: str = "", portfolio_url: str = "", linkedin_url: str = "") -> str:
    """Generate a clear, natural reply to an HR's email."""
    sender_name = sender_name.strip() if sender_name else "[Your Name]"
    links = []
    if portfolio_url and portfolio_url.strip(): links.append(f"Portfolio: {portfolio_url.strip()}")
    if github_url and github_url.strip(): links.append(f"GitHub: {github_url.strip()}")
    if linkedin_url and linkedin_url.strip(): links.append(f"LinkedIn: {linkedin_url.strip()}")
    links_str = " | ".join(links)

    prompt = f"""Write a clear, direct, and conversational email reply to a Hiring Manager / HR at {company}.
Sound like a capable, thoughtful human engineer answering their questions directly.

My Previous Email:
{previous_email_body[:2000]}

HR's Email:
{hr_message[:3000]}

My Quick Instructions / Answers for the Reply:
{user_instructions}

My Resume Context (for any additional info if needed):
{resume_text[:12000]}

Task: Draft the email reply body answering their message directly using my instructions. Keep it natural, direct, and concise. Avoid stiff corporate formulas.
DO NOT use HTML tags like <br>. Use literal newline characters for spacing.
NEVER use em-dashes (—) or semicolons (;).
CRITICAL: DO NOT include ANY sign-off, signature, "Best", "Best regards", your name, or any links/URLs at the end. The system appends it automatically. End the email body strictly with the final sentence's punctuation."""
    
    result_body = call_gemini(prompt, json_mode=False, temperature=0.4).strip()
    result_body = validate_email_body(result_body, sender_name)

    if sender_name:
        signature = f"\n\nBest,\n{sender_name}"
        if links_str:
            signature += f"\n{links_str}"
    elif links_str:
        signature = f"\n\n{links_str}"
    else:
        signature = ""

    return result_body + signature


def validate_email_body(body: str, sender_name: str = "") -> str:
    """Post-generation validation: strip placeholders, HTML tags, duplicate signatures, AI clichés, and sanitize greetings."""
    import re as _re

    # Strip leaked HTML tags
    body = _re.sub(r'<br\s*/?>', '\n', body)
    body = _re.sub(r'</?(?:p|div|span|b|i|u|strong|em)[^>]*>', '', body)

    # Convert stiff/robotic greetings if they slip through
    body = _re.sub(r'(?i)^\s*dear\s+hiring\s+manager\s*,?', 'Hi team,', body)
    body = _re.sub(r'(?i)^\s*dear\s+sir\s*/?\s*madam\s*,?', 'Hi team,', body)
    body = _re.sub(r'(?i)^\s*dear\s+([A-Z][a-z]+)\s*,?', r'Hi \1,', body)
    body = _re.sub(r'(?i)^\s*to\s+whom\s+it\s+may\s+concern\s*,?', 'Hi team,', body)

    # Strip classic AI opening fluff sentences cleanly
    body = _re.sub(r'(?i)\bI\s+hope\s+this\s+(?:email\s+)?finds\s+you\s+well[.,!\s]*', '', body)
    body = _re.sub(r'(?i)\bI\s+am\s+writing\s+to\s+(?:express\s+my\s+(?:enthusiastic\s+)?interest\s+in|apply\s+for)[^.,\n]*[.,\n]*', '', body)

    # Clean up corporate buzzwords without breaking sentence syntax
    ai_phrase_replacements = [
        (r'(?i)\bproven\s+track\s+record\b', 'hands-on experience'),
        (r'(?i)\bdynamic\s+environment\b', 'fast-paced team'),
        (r'(?i)\besteemed\s+(?:company|organization)\b', 'team'),
        (r'(?i)\bleverage\s+my\s+skills\b', 'apply my experience'),
        (r'(?i)\bvaluable\s+asset\b', 'solid contributor'),
        (r'(?i)\bat\s+your\s+earliest\s+convenience\b', 'whenever you have a moment'),
    ]
    for pattern, replacement in ai_phrase_replacements:
        body = _re.sub(pattern, replacement, body)

    # Convert AI em-dashes and semicolons to clean human punctuation
    body = body.replace(' — ', ' - ').replace('—', ' - ').replace(' – ', ' - ').replace('–', ' - ')
    body = body.replace(' ; ', '. ').replace(';', ',')

    # Replace common leftover placeholders
    placeholders = ['[Your Name]', '[your name]', '[HR Name]', '[Hiring Manager Name]',
                    '[Company Name]', '[Your Email]', '[Your Phone]', '[Hiring Manager]']
    for ph in placeholders:
        if ph.lower() == '[your name]' and sender_name:
            body = body.replace(ph, sender_name)
            body = body.replace(ph.title(), sender_name)
        else:
            body = body.replace(ph, '')

    # Remove duplicate signature blocks (keep only the last one)
    parts = _re.split(r'(?i)\n\n\s*(?:best\s+regards|best|warm\s+regards|sincerely)\s*,?\s*\n', body)
    if len(parts) > 2:
        body = parts[0] + '\n\nBest,\n' + parts[-1]

    # Clean up excessive blank lines (3+ newlines -> 2)
    body = _re.sub(r'\n{3,}', '\n\n', body)

    # Clean up double periods or leading whitespace on lines
    body = _re.sub(r'\.{2,}', '.', body)
    body = _re.sub(r'^[ \t]+', '', body, flags=_re.MULTILINE)

    return body.strip()
