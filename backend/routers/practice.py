# backend/routers/practice.py
# POST /api/practice/check   — 유사도 판정만 (암기카드 모드)
# POST /api/practice/complete — 카드 1장 완료 기록 (테스트 모드, 카드당 1회 차감)
# POST /api/conversation/prompt — AI가 대화 질문 생성
# POST /api/conversation/evaluate — 학생 답변 1~10점 평가

import re
import json
import asyncio
from datetime import datetime, timezone
from difflib import SequenceMatcher

import anthropic
import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.config import settings
from backend.utils.database import get_db

router = APIRouter()
claude = anthropic.Anthropic(api_key=settings.anthropic_api_key)

SIMILARITY_THRESHOLD = 0.6


# ── 공통 유틸 ──────────────────────────────────────────────────────

class CheckRequest(BaseModel):
    token: str
    card_id: int
    user_answer: str
    target_sentence: str


class CompleteRequest(BaseModel):
    token: str
    card_id: int
    passed: bool


class PromptRequest(BaseModel):
    token: str
    target_sentence: str
    topic: str


class EvaluateRequest(BaseModel):
    token: str
    target_sentence: str
    topic: str
    user_answer: str   # STT로 변환된 학생 발화


class SeqJudgeRequest(BaseModel):
    token: str
    target_sentence: str   # 이번 단계의 정답 문장
    added: str             # 이번 단계에서 새로 붙은 덩어리
    spoken: str            # STT로 변환된 학생 발화


class SeqFeedbackRequest(BaseModel):
    token: str
    target_sentence: str   # 이번 단계의 정답 문장
    spoken: str            # STT로 변환된 학생 발화


def _normalize(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


def _get_active_user(db, token: str):
    result = (
        db.table("users")
        .select("id, is_active")
        .eq("access_token", token)
        .single()
        .execute()
    )
    user = result.data
    if not user or not user["is_active"]:
        raise HTTPException(status_code=401, detail="인증이 필요합니다.")
    return user


def _count_today(db, user_id: str) -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    result = (
        db.table("usage_logs")
        .select("id", count="exact")
        .eq("user_id", user_id)
        .gte("created_at", f"{today}T00:00:00+00:00")
        .execute()
    )
    return result.count or 0


# ── 암기카드 모드 ──────────────────────────────────────────────────

@router.post("/practice/check")
async def check_answer(body: CheckRequest):
    """유사도 판정만 — DB 기록 없음 (암기카드 모드 재시도 자유)"""
    db = get_db()
    _get_active_user(db, body.token)
    score = _similarity(body.user_answer, body.target_sentence)
    return {"passed": score >= SIMILARITY_THRESHOLD, "similarity": round(score, 2)}


@router.post("/practice/complete")
async def complete_card(body: CompleteRequest):
    """카드 1장 완료 시 호출 — 대화하기 모드에서 하루 10회 차감"""
    db = get_db()
    user = _get_active_user(db, body.token)
    used_today = _count_today(db, user["id"])

    if used_today >= settings.daily_limit:
        raise HTTPException(
            status_code=429,
            detail=f"오늘 대화하기 횟수({settings.daily_limit}회)를 모두 사용했습니다. 내일 다시 도전하세요! 🌟",
        )

    db.table("usage_logs").insert({
        "user_id": user["id"],
        "card_id": body.card_id,
        "passed": body.passed,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }).execute()

    return {
        "used_today": used_today + 1,
        "limit": settings.daily_limit,
        "remaining": settings.daily_limit - (used_today + 1),
    }


# ── 대화하기 모드 ──────────────────────────────────────────────────

@router.post("/conversation/prompt")
async def generate_prompt(body: PromptRequest):
    """학생이 target_sentence를 자연스럽게 말할 수 있도록 AI가 영어로 질문 생성"""
    db = get_db()
    _get_active_user(db, body.token)

    message = claude.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=200,
        messages=[{
            "role": "user",
            "content": f"""You are a friendly English conversation partner practicing with a Korean business English learner.

Topic: {body.topic}
Target expression the student should use: "{body.target_sentence}"

Write ONE short, natural English question or prompt (1-2 sentences) that would naturally lead the student to respond using the target expression above. The question should feel like real conversation, not a drill.

Reply with ONLY the question — no labels, no explanation, no quotes."""
        }]
    )
    prompt_text = message.content[0].text.strip()
    return {"prompt": prompt_text}


@router.post("/conversation/evaluate")
async def evaluate_answer(body: EvaluateRequest):
    """학생 답변을 1~10점으로 평가 — 유창성/문법/의미 전달 종합"""
    db = get_db()
    _get_active_user(db, body.token)

    message = claude.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=400,
        messages=[{
            "role": "user",
            "content": f"""You are a friendly English speaking coach for Korean learners.

The student just studied this flashcard:
Target expression: "{body.target_sentence}"
Topic: {body.topic}

The student's spoken answer (transcribed): "{body.user_answer}"

Evaluate and respond with ONLY valid JSON in this exact format:
{{
  "level": <integer 1-4>,
  "score": <integer 1-10>,
  "score_reason": "<one sentence in Korean>",
  "model_answer": "{body.target_sentence}",
  "coach_comment": "<1-2 sentences in Korean>",
  "retry_flashcard": <true|false>
}}

Scoring guide — focus on MEANING and GRAMMAR, not exact wording:
- Level 4 (score 9-10): Grammatically correct and conveys the same meaning as the target. Minor word differences (e.g. "who" vs "that", synonym substitutions) are FINE and should score Level 4. → coach_comment: 문법도 맞고 의미도 완벽해요! 훌륭해요 🌟, retry_flashcard: false
- Level 3 (score 7-8): Meaning is clear and grammar is mostly correct, even if phrasing differs from target. → coach_comment: 의미가 잘 전달됐어요! 자연스럽게 잘 말했어요 👍, retry_flashcard: false
- Level 2 (score 5-6): Meaning is partially conveyed but has noticeable grammar errors or incomplete sentences. → coach_comment: 의미는 통했어요! 문법을 조금 더 다듬어봐요 💪, retry_flashcard: false
- Level 1 (score 1-4): Off-topic, incomprehensible, or too short/incomplete to evaluate. → coach_comment: 암기카드로 돌아가서 표현을 다시 익혀봐요! 할 수 있어요 🔄, retry_flashcard: true

IMPORTANT: "who" vs "that", "a" vs "the", word order variations, synonym use — these are ALL acceptable if grammatically valid. Judge meaning and grammar, never penalize for not using the exact target words.
Be generous for Level 2 and 3 — reward communication even if imperfect."""
        }]
    )

    raw = message.content[0].text.strip()
    match = re.search(r"\{[\s\S]*\}", raw)
    try:
        result = json.loads(match.group() if match else raw)
    except Exception:
        result = {
            "level": 2,
            "score": 5,
            "score_reason": "평가 중 오류가 발생했습니다.",
            "model_answer": body.target_sentence,
            "coach_comment": "다시 한번 도전해보세요!",
            "retry_flashcard": False
        }

    return result


# ── jEV 2단계 평가 ────────────────────────────────────────────────

@router.post("/conversation/evaluate-quick")
async def evaluate_quick(body: EvaluateRequest):
    """jEV로 즉시 판단 — 문법/완성도/의미/자연스러움 항목별 반환 (0.3~0.5초 목표)"""
    db = get_db()
    _get_active_user(db, body.token)

    payload = {
        "model": "jev-latest",
        "state": {
            "target": body.target_sentence,
            "spoken": body.user_answer,
            "topic": body.topic
        },
        "questions": {
            "level": {
                "type": "choice",
                "instructions": "How well did the student express the target sentence?",
                "criteria": {
                    "4": "Grammatically correct and conveys the same meaning as the target. Minor word-order or synonym differences are acceptable.",
                    "3": "Meaning is clear and mostly correct, even if phrasing differs from the target.",
                    "2": "Meaning is partially conveyed but has noticeable grammar errors or incomplete sentences.",
                    "1": "Off-topic, incomprehensible, or too short to evaluate."
                }
            },
            "grammar_ok": {
                "type": "noul",
                "instructions": "The spoken answer is grammatically correct English."
            },
            "length_ok": {
                "type": "noul",
                "instructions": "The spoken answer is a complete sentence, not too short or fragmented."
            },
            "meaning_match": {
                "type": "noul",
                "instructions": "The spoken answer conveys the same core meaning as the target expression."
            },
            "naturalness": {
                "type": "score",
                "instructions": "How natural does the spoken answer sound as a native English expression?",
                "criteria": ["Unnatural/broken", "Somewhat natural", "Natural", "Very natural"]
            }
        }
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(
                "https://api.typesafe.ai/v1/systemone",
                headers={
                    "Authorization": f"Bearer {settings.typesafe_api_key}",
                    "Content-Type": "application/json"
                },
                json=payload
            )
            r.raise_for_status()
            ans = r.json()["answers"]
    except Exception:
        # jEV 실패 시 fallback — 유사도 기반 간이 판단
        sim = _similarity(body.user_answer, body.target_sentence)
        level = 4 if sim >= 0.85 else 3 if sim >= 0.65 else 2 if sim >= 0.4 else 1
        return {
            "level": level,
            "score": {4: 9, 3: 7, 2: 5, 1: 2}[level],
            "grammar_ok": sim >= 0.65,
            "length_ok": len(body.user_answer.split()) >= 4,
            "meaning_match": sim >= 0.65,
            "naturalness": 2,
            "model_answer": body.target_sentence,
            "retry_flashcard": level == 1,
            "fallback": True
        }

    level_str = ans["level"]["choice"]
    try:
        level = int(level_str)
    except (ValueError, TypeError):
        level = 2

    level = max(1, min(4, level))
    score_map = {4: 9, 3: 7, 2: 5, 1: 2}

    return {
        "level": level,
        "score": score_map[level],
        "grammar_ok":    ans["grammar_ok"]["noul"] > 0.6,
        "length_ok":     ans["length_ok"]["noul"] > 0.6,
        "meaning_match": ans["meaning_match"]["noul"] > 0.6,
        "naturalness":   ans["naturalness"]["score"],
        "model_answer":  body.target_sentence,
        "retry_flashcard": level == 1
    }


@router.post("/conversation/evaluate-detail")
async def evaluate_detail(body: EvaluateRequest):
    """Claude로 한 줄 커스텀 코멘트 생성 — evaluate-quick 직후 백그라운드 호출용"""
    db = get_db()
    _get_active_user(db, body.token)

    message = claude.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=180,
        messages=[{
            "role": "user",
            "content": f"""You are a friendly English speaking coach for Korean learners.

Target expression: "{body.target_sentence}"
Topic: {body.topic}
Student's spoken answer: "{body.user_answer}"

Write ONE short, specific coaching comment in Korean (1–2 sentences).
- Point out the most notable strength OR the single most important thing to fix.
- Be encouraging and concrete — mention actual words or phrases from the student's answer if relevant.
- Do NOT repeat the full target sentence. Do NOT use generic phrases like "잘했어요" alone.

Reply with ONLY the comment text, no labels or quotes."""
        }]
    )

    return {"coach_comment": message.content[0].text.strip()}


# ── 단계 연습: 구조가 달라도 의미가 같은지 jEV로 2차 판정 ─────────────

SEQ_JUDGE_THRESHOLD = 0.6


@router.post("/practice/seq-judge")
async def seq_judge(body: SeqJudgeRequest):
    """단계 연습 2차 판정 — 단어 비교에 실패했을 때만 호출됨.
    문법이 맞고, 전체 의미가 같고, 새로 붙은 덩어리의 의미까지 말했으면 통과.
    jEV를 쓸 수 없으면 available=False (프론트는 엄격한 단어 판정 결과를 그대로 유지)."""
    db = get_db()
    _get_active_user(db, body.token)

    spoken = body.spoken.strip()[:400]
    if not spoken or not settings.typesafe_api_key:
        return {"available": False, "passed": False}

    payload = {
        "model": "jev-latest",
        "state": {
            "target": body.target_sentence[:400],
            "added": body.added[:300],
            "spoken": spoken,
        },
        "questions": {
            "grammar_ok": {
                "type": "noul",
                "instructions": "The 'spoken' sentence is grammatically correct, natural English.",
            },
            "meaning_match": {
                "type": "noul",
                "instructions": "The 'spoken' sentence expresses the same overall meaning as the 'target' sentence, even if the wording or sentence structure is different.",
            },
            "covers_added": {
                "type": "noul",
                "instructions": "The 'spoken' sentence clearly expresses the idea of the 'added' phrase.",
            },
        },
    }

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.post(
                "https://api.typesafe.ai/v1/systemone",
                headers={
                    "Authorization": f"Bearer {settings.typesafe_api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            r.raise_for_status()
            ans = r.json()["answers"]
        g = float(ans["grammar_ok"]["noul"])
        m = float(ans["meaning_match"]["noul"])
        c = float(ans["covers_added"]["noul"])
    except Exception:
        return {"available": False, "passed": False}

    passed = g >= SEQ_JUDGE_THRESHOLD and m >= SEQ_JUDGE_THRESHOLD and c >= SEQ_JUDGE_THRESHOLD
    return {
        "available": True,
        "passed": passed,
        "grammar_ok": g >= SEQ_JUDGE_THRESHOLD,
        "meaning_match": m >= SEQ_JUDGE_THRESHOLD,
        "covers_added": c >= SEQ_JUDGE_THRESHOLD,
    }


# ── 단계 연습: 통과한 발화에 대한 AI 텍스트 피드백 (통과 판정과 별개로 뒤따라 표시) ──

@router.post("/practice/seq-feedback")
async def seq_feedback(body: SeqFeedbackRequest):
    """통과는 이미 끝난 상태에서, 문법·빠진 단어·자연스러움을 한국어로 짧게 짚어줌.
    실패하면 빈 문자열 — 프론트는 피드백 칸을 숨김 (통과에는 영향 없음)."""
    db = get_db()
    _get_active_user(db, body.token)

    spoken = body.spoken.strip()[:400]
    if not spoken:
        return {"feedback": ""}

    prompt = f"""You are a friendly English speaking coach for Korean learners.

Target sentence: "{body.target_sentence[:400]}"
The student's spoken answer (speech-recognition transcript): "{spoken}"

The student already passed this step. Write a short coaching comment in Korean (1-2 sentences).
- The transcript comes from speech recognition: ignore capitalization, punctuation, and small recognition glitches.
- If there is a grammar error, a missing/changed word, or an unnatural phrase, point out the single most important one and show the corrected English phrase.
- If the structure differs from the target but is correct, say so briefly and mention what the target sentence does differently.
- If it is essentially fine, give one specific, encouraging remark. Do not invent problems.

Reply with ONLY the comment text, no labels or quotes."""

    try:
        message = await asyncio.to_thread(
            lambda: claude.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=220,
                messages=[{"role": "user", "content": prompt}],
            )
        )
        return {"feedback": message.content[0].text.strip()}
    except Exception:
        return {"feedback": ""}
