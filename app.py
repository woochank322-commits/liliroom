import json
import logging
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta
from threading import Lock
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, request, abort
import speech_recognition as sr

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    MessagingApiBlob,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    AudioMessageContent,
    ImageMessageContent,
    MemberJoinedEvent,
    MemberLeftEvent,
    MessageEvent,
    TextMessageContent,
)

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("auth_room_bot")

CHANNEL_ACCESS_TOKEN = (
    os.getenv("AUTH_LINE_CHANNEL_ACCESS_TOKEN")
    or os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
)
CHANNEL_SECRET = (
    os.getenv("AUTH_LINE_CHANNEL_SECRET")
    or os.getenv("LINE_CHANNEL_SECRET")
)
UPSTASH_REDIS_REST_URL = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip()
UPSTASH_REDIS_REST_TOKEN = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()

ADMIN_USER_IDS = {
    uid.strip()
    for uid in (
        os.getenv("AUTH_ADMIN_USER_IDS")
        or os.getenv("ADMIN_USER_IDS")
        or ""
    ).split(",")
    if uid.strip()
}

if not CHANNEL_ACCESS_TOKEN or not CHANNEL_SECRET:
    raise ValueError(
        "인증방 봇용 LINE_CHANNEL_ACCESS_TOKEN과 LINE_CHANNEL_SECRET 환경 변수를 설정해주세요."
    )

app = Flask(__name__)
configuration = Configuration(access_token=CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(CHANNEL_SECRET)

KST = ZoneInfo("Asia/Seoul")
AUTH_STORE_PATH = "/tmp/auth_verified_members.json"
REDIS_AUTH_KEY_PREFIX = "velvet:auth:verified"
auth_lock = Lock()

ALLOWED_BIRTH_YEARS = set(range(2000, 2012))
VOICE_VERIFY_TTL_SECONDS = 1800
COMPANION_EMOJI = "🪐"
COMPANION_TOKENS = {"동반", "동반자", "동반유", "동반있음", "유", "있음", "o", "yes"}
NEGATIVE_COMPANION_TOKENS = {"무", "없음", "불가", "안함", "안 함", "x", "no", "n"}

redis_client = None
if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
    try:
        from upstash_redis import Redis

        redis_client = Redis(
            url=UPSTASH_REDIS_REST_URL,
            token=UPSTASH_REDIS_REST_TOKEN,
        )
        logger.info("[STORAGE] Upstash Redis connected for auth room bot")
    except Exception as e:
        logger.warning("[STORAGE] Redis init failed, falling back to /tmp JSON: %s", e)

AUTH_WELCOME_MESSAGE = (
    "★ 𝑬𝒕𝒉𝒆𝒓𝒆𝒂𝒍 인증서 ★\n\n"
    "1.사용할 두글자 닉네임 : \n\n"
    "2. 성별 : \n\n"
    "3. 나이 ( 년생 ) : \n\n"
    "4. 사는곳 : \n\n"
    "5. 초대자 : \n\n"
    "6. 동반 유 / 무 :\n"
    "있다면 이름 :\n\n"
    "복붙하여 작성 부탁드립니다."
)

GENDER_AGE_AUTH_MESSAGE = (
    "★ 성별 인증 • 나이 인증 ★\n\n"
    "1. 성별 인증\n"
    "라인 녹음기로 오늘 날짜 + 시간 + 닉네임을 말한 후 전송\n\n"
    "2. 나이 인증\n"
    "방법 ① (토스 앱) : 생년월일 + 현재 시간이 모두 보이도록 캡처\n\n"
    "방법 ② (신분증/학생증) : 포스트잇에 현재 시간 + 닉네임을 적어 신분증 옆에 두고 촬영\n\n"
    "* 나이 인증은 두 가지 방법 중 선택\n\n"
    "* 인증 사진 삭제 금지"
)

AUTH_COMPLETE_MESSAGE = (
    "★ 인증 완료 ★\n\n"
    "관리자가 제공한 닉네임으로 닉네임 변경 / 프사 본인으로 변경\n\n"
    "모두 완료시 방 나가기 해주세요."
)

AGE_RESTRICTED_MESSAGE = "00 ~ 11년생만 입장할 수 있습니다."
ADMIN_ONLY_MESSAGE = "⛔ 관리자만 사용 가능합니다."

MY_ID_TRIGGERS = {"/내아이디", "내아이디"}
STATUS_TRIGGERS = {"/인증현황", "인증현황"}
RESET_TRIGGERS = {"/인증초기화", "인증초기화"}

SUPERSCRIPT_MAP = str.maketrans({
    "0": "⁰",
    "1": "¹",
    "2": "²",
    "3": "³",
    "4": "⁴",
    "5": "⁵",
    "6": "⁶",
    "7": "⁷",
    "8": "⁸",
    "9": "⁹",
})

KOREAN_NUMBER_MAP = {
    "영": 0, "공": 0,
    "일": 1, "한": 1, "하나": 1,
    "이": 2, "두": 2, "둘": 2,
    "삼": 3, "세": 3, "셋": 3,
    "사": 4, "네": 4, "넷": 4,
    "오": 5, "다섯": 5,
    "육": 6, "륙": 6, "여섯": 6,
    "칠": 7, "일곱": 7,
    "팔": 8, "여덟": 8,
    "구": 9, "아홉": 9,
    "십": 10, "열": 10,
    "스물": 20, "스무": 20,
    "서른": 30,
    "마흔": 40,
    "쉰": 50,
}

collected_profiles: dict[str, dict] = {}
profile_lock = Lock()


def get_now_kst() -> datetime:
    return datetime.now(KST)


def get_today_kst() -> str:
    return get_now_kst().strftime("%Y-%m-%d")


def get_redis_auth_key(date_str: str | None = None) -> str:
    target_date = date_str or get_today_kst()
    return f"{REDIS_AUTH_KEY_PREFIX}:{target_date}"


def load_auth_store() -> dict:
    today = get_today_kst()

    if redis_client is not None:
        try:
            raw = redis_client.get(get_redis_auth_key(today))
            if raw:
                data = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(data, dict):
                    return data
            return {}
        except Exception as e:
            logger.warning("[AUTH] redis load failed: %s", e)

    if not os.path.exists(AUTH_STORE_PATH):
        return {}
    try:
        with open(AUTH_STORE_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
            if isinstance(payload, dict):
                if payload.get("date") != today:
                    return {}
                rooms = payload.get("rooms")
                return rooms if isinstance(rooms, dict) else {}
            return {}
    except Exception:
        return {}


def save_auth_store(store: dict):
    today = get_today_kst()

    if redis_client is not None:
        try:
            redis_client.set(
                get_redis_auth_key(today),
                json.dumps(store, ensure_ascii=False),
                ex=259200,
            )
        except Exception as e:
            logger.warning("[AUTH] redis save failed: %s", e)

    try:
        payload = {"date": today, "rooms": store}
        with open(AUTH_STORE_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception as e:
        logger.warning("[AUTH] failed to persist auth members: %s", e)


auth_store = load_auth_store()


def get_chat_id(source) -> str:
    return (
        getattr(source, "group_id", None)
        or getattr(source, "room_id", None)
        or getattr(source, "user_id", None)
        or "default_auth_room"
    )


def is_admin(user_id: str | None) -> bool:
    if not user_id or not ADMIN_USER_IDS:
        return False
    return user_id in ADMIN_USER_IDS


def extract_two_char_nick(raw_nick: str) -> str:
    cleaned = (raw_nick or "").strip()
    if "_" in cleaned:
        cleaned = cleaned.split("_", 1)[0].strip()
    chars = re.findall(r"[가-힣A-Za-z0-9]", cleaned)
    if chars:
        return "".join(chars[:2])
    return cleaned[:2]


def _is_companion_flag(token: str) -> bool:
    t = (token or "").strip().lower()
    if not t:
        return False
    return t in COMPANION_TOKENS or "동반" in t


def _parse_companion_value(raw_val: str) -> bool:
    val = (raw_val or "").strip().lower()
    if not val:
        return False
    if val in NEGATIVE_COMPANION_TOKENS or val.startswith("무") or "없음" in val:
        return False
    return _is_companion_flag(val)


def _infer_birth_year(age_or_year: str, now_kst: datetime) -> int | None:
    if not age_or_year:
        return None

    text = age_or_year.strip()

    m4 = re.search(r"\b(19\d{2}|20\d{2})\b", text)
    if m4:
        return int(m4.group(1))

    m2 = re.search(r"(?<!\d)(\d{2})\s*년생?", text)
    if m2:
        yy = int(m2.group(1))
        current_yy = now_kst.year % 100
        century = 2000 if yy <= current_yy + 1 else 1900
        return century + yy

    m_num = re.fullmatch(r"0?(\d{1,2})", text)
    if m_num:
        raw_digits = m_num.group(0)
        val = int(m_num.group(1))
        if raw_digits.startswith("0") and 0 <= val <= 11:
            return 2000 + val
        if 0 <= val <= 11:
            return 2000 + val
        if 12 <= val <= 99:
            return now_kst.year - val + 1

    m_age = re.search(r"(\d{1,2})\s*(?:살|세)", text)
    if m_age:
        val = int(m_age.group(1))
        if 1 <= val <= 99:
            return now_kst.year - val + 1

    return None


def is_allowed_birth_year(age_or_year: str, now_kst: datetime | None = None) -> bool:
    ref = now_kst or get_now_kst()
    birth_year = _infer_birth_year(age_or_year, ref)
    if birth_year is None:
        return False
    return birth_year in ALLOWED_BIRTH_YEARS


def _is_male(gender_text: str) -> bool:
    g = (gender_text or "").strip().lower()
    return any(k in g for k in ("남", "남성", "남자", "m", "male"))


def update_collected_info(user_id: str, text: str) -> tuple[bool, bool]:
    if not user_id or not text:
        return False, True

    nick_match = re.search(r"(?:사용할\s*두글자\s*닉네임|닉네임)\s*[:：]\s*([^\n]+)", text)
    gender_match = re.search(r"성별\s*[:：]\s*([^\n]+)", text)
    age_match = re.search(r"(?:나이\s*(?:\(\s*년생\s*\)|년생)?|년생)\s*[:：]\s*([^\n]+)", text)
    companion_match = re.search(r"동반\s*유\s*/\s*무\s*[:：]\s*([^\n]+)", text)
    companion_name_match = re.search(r"있다면\s*이름\s*[:：]\s*([^\n]+)", text)

    matched_any = False
    with profile_lock:
        current = dict(collected_profiles.get(user_id, {}))
        if nick_match and nick_match.group(1).strip():
            current["nickname"] = extract_two_char_nick(nick_match.group(1).strip())
            matched_any = True
        if gender_match and gender_match.group(1).strip():
            current["gender"] = gender_match.group(1).strip()
            matched_any = True
        if age_match and age_match.group(1).strip():
            current["age_or_year"] = age_match.group(1).strip()
            matched_any = True

        male_flag = _is_male(current.get("gender", ""))
        if companion_match and companion_match.group(1).strip():
            c_val = companion_match.group(1).strip()
            current["companion"] = _parse_companion_value(c_val) and male_flag
        elif companion_name_match and companion_name_match.group(1).strip():
            c_name = companion_name_match.group(1).strip()
            if _parse_companion_value(c_name):
                current["companion"] = male_flag

        if not male_flag:
            current["companion"] = False

        has_cert_marker = (
            "𝑬𝒕𝒉𝒆𝒓𝒆𝒂𝒍 인증서" in text
            or "Ethereal 인증서" in text
            or "동반 유 / 무" in text
        )
        detected = matched_any or has_cert_marker

        if detected and current:
            current["complete"] = bool(
                current.get("nickname")
                and current.get("gender")
                and current.get("age_or_year")
            )
            collected_profiles[user_id] = current

    if not detected:
        return False, True

    age_str = current.get("age_or_year", "") if user_id in collected_profiles else ""
    if age_str and not is_allowed_birth_year(age_str):
        return True, False

    return True, True


def mark_voice_verified(user_id: str, now_kst: datetime):
    if not user_id:
        return
    with profile_lock:
        current = dict(collected_profiles.get(user_id, {}))
        current["voice_verified"] = True
        current["voice_verified_at"] = now_kst.timestamp()
        collected_profiles[user_id] = current


def has_valid_voice_verified(user_id: str, now_kst: datetime) -> bool:
    if not user_id:
        return False
    with profile_lock:
        current = collected_profiles.get(user_id)
        if not current or not current.get("voice_verified"):
            return False
        verified_at = current.get("voice_verified_at")
        if verified_at is None:
            return False
        if (now_kst.timestamp() - float(verified_at)) > VOICE_VERIFY_TTL_SECONDS:
            current["voice_verified"] = False
            collected_profiles[user_id] = current
            return False
        return True


def consume_voice_verified(user_id: str):
    if not user_id:
        return
    with profile_lock:
        current = collected_profiles.get(user_id)
        if current:
            current["voice_verified"] = False
            collected_profiles[user_id] = current


def find_collected_profile_by_nick(two_char_nick: str) -> dict | None:
    target = extract_two_char_nick(two_char_nick)
    if not target:
        return None
    with profile_lock:
        for uid, prof in reversed(list(collected_profiles.items())):
            stored_nick = extract_two_char_nick(prof.get("nickname") or "")
            if stored_nick == target:
                copied = dict(prof)
                copied["user_id"] = uid
                return copied
    return None


def _infer_age_number(age_or_year: str, now_kst: datetime) -> int | None:
    birth_year = _infer_birth_year(age_or_year, now_kst)
    if birth_year is None:
        return None
    return max(1, now_kst.year - birth_year + 1)


def _gender_emoji(gender_text: str) -> str:
    if _is_male(gender_text):
        return "🌪️"
    return "💫"


def _resolve_badge_emoji(gender: str = "", companion: bool = False) -> str:
    if companion and _is_male(gender):
        return COMPANION_EMOJI
    return _gender_emoji(gender)


def build_formatted_nickname(
    nickname: str,
    gender: str = "",
    age_or_year: str = "",
    companion: bool = False,
    now_kst: datetime | None = None,
) -> str:
    ref = now_kst or get_now_kst()
    clean_nick = extract_two_char_nick(nickname) or "멤버"
    emoji = _resolve_badge_emoji(gender=gender, companion=companion)
    age_num = _infer_age_number(age_or_year, ref)

    if age_num is not None:
        sup_age = str(age_num).translate(SUPERSCRIPT_MAP)
        return f"{clean_nick}_{sup_age}{emoji}"
    return f"{clean_nick}{emoji}"


def generate_nickname_from_input(raw_input: str, now_kst: datetime | None = None) -> str | None:
    if not raw_input or "\n" in raw_input.strip():
        return None
    parts = [p.strip() for p in re.split(r"[\s,/|]+", raw_input.strip()) if p.strip()]
    if len(parts) not in (3, 4):
        return None

    nick = extract_two_char_nick(parts[0])
    gender = parts[1]
    age_or_year = parts[2]
    companion = False

    if len(parts) == 4:
        if _parse_companion_value(parts[3]):
            companion = True
        else:
            return None

    if not nick or not gender or not age_or_year:
        return None
    if not re.fullmatch(r"[가-힣A-Za-z0-9]{1,4}", parts[0]):
        return None
    if gender.lower() not in {"여", "녀", "여성", "여자", "남", "남성", "남자", "f", "female", "m", "male"}:
        return None
    if _infer_birth_year(age_or_year, now_kst or get_now_kst()) is None:
        return None

    return build_formatted_nickname(
        nickname=nick,
        gender=gender,
        age_or_year=age_or_year,
        companion=companion,
        now_kst=now_kst,
    )


def _parse_korean_number(token: str) -> int | None:
    token = token.strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)

    total = 0
    partial = 0
    matched = False

    for prefix, val in (("스물", 20), ("스무", 20), ("서른", 30), ("마흔", 40), ("쉰", 50)):
        if token.startswith(prefix):
            total += val
            token = token[len(prefix):]
            matched = True
            break

    if "십" in token:
        parts = token.split("십", 1)
        tens_unit = KOREAN_NUMBER_MAP.get(parts[0], 1 if not parts[0] else None)
        if tens_unit is None:
            return None
        total += tens_unit * 10
        token = parts[1]
        matched = True
    elif "열" in token:
        parts = token.split("열", 1)
        tens_unit = KOREAN_NUMBER_MAP.get(parts[0], 1 if not parts[0] else None)
        if tens_unit is None:
            return None
        total += tens_unit * 10
        token = parts[1]
        matched = True

    if token:
        if token in KOREAN_NUMBER_MAP:
            partial = KOREAN_NUMBER_MAP[token]
            matched = True
        else:
            for ch in token:
                if ch in KOREAN_NUMBER_MAP:
                    partial += KOREAN_NUMBER_MAP[ch]
                    matched = True
                else:
                    return None

    return (total + partial) if matched else None


def _extract_numbers_with_unit(transcript: str, unit_pattern: str) -> list[int]:
    results: list[int] = []
    for m in re.finditer(rf"(\d+)\s*{unit_pattern}", transcript):
        results.append(int(m.group(1)))

    kor_token_re = r"[일이삼사오육칠팔구십한두세네다섯여섯일곱여덟아홉열스물스무서른마흔쉰]+"
    for m in re.finditer(rf"({kor_token_re})\s*{unit_pattern}", transcript):
        val = _parse_korean_number(m.group(1))
        if val is not None:
            results.append(val)

    return results


def verify_spoken_date_and_time(transcript: str, now_kst: datetime | None = None) -> tuple[bool, str]:
    ref = now_kst or get_now_kst()
    clean = (transcript or "").strip()
    if not clean:
        return False, "음성이 인식되지 않았습니다."

    expected_month = ref.month
    expected_day = ref.day

    spoken_months = _extract_numbers_with_unit(clean, "월")
    spoken_days = _extract_numbers_with_unit(clean, "일")
    slash_date_ok = bool(re.search(rf"\b0?{expected_month}\s*[/월.-]\s*0?{expected_day}\b", clean))

    if spoken_months and expected_month not in spoken_months:
        return False, f"날짜(월)가 현재({expected_month}월)와 다릅니다."

    if not ((expected_day in spoken_days) or slash_date_ok):
        return False, f"오늘 날짜({expected_month}월 {expected_day}일)가 정확히 인식되지 않았습니다."

    allowed_times = [
        ref - timedelta(minutes=1),
        ref,
        ref + timedelta(minutes=1),
    ]

    spoken_hours = _extract_numbers_with_unit(clean, "(?:시|시간)")
    spoken_minutes = _extract_numbers_with_unit(clean, "분")
    if not spoken_minutes and "정각" in clean:
        spoken_minutes = [0]

    colon_pairs = [
        (int(h), int(mn))
        for h, mn in re.findall(r"\b(\d{1,2})\s*[:시]\s*(\d{1,2})\s*분?\b", clean)
    ]

    for cand in allowed_times:
        h24 = cand.hour
        h12 = h24 % 12 or 12
        mn = cand.minute

        if ((h24 in spoken_hours) or (h12 in spoken_hours)) and (mn in spoken_minutes):
            return True, "검증 통과"

        for ch_h, ch_m in colon_pairs:
            if ch_m == mn and (ch_h == h24 or ch_h == h12):
                return True, "검증 통과"

    return False, f"현재 시간({ref.strftime('%H:%M')} ±1분)이 정확히 인식되지 않았습니다."


def transcribe_line_audio(message_id: str) -> str:
    with ApiClient(configuration) as api_client:
        blob_api = MessagingApiBlob(api_client)
        audio_bytes = blob_api.get_message_content(message_id)

    if not audio_bytes:
        raise RuntimeError("음성 파일 데이터가 비어 있습니다.")

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, "input_audio")
        wav_path = os.path.join(tmpdir, "converted.wav")

        with open(in_path, "wb") as f:
            f.write(audio_bytes)

        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", in_path, "-ac", "1", "-ar", "16000", wav_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if proc.returncode != 0 or not os.path.exists(wav_path):
            raise RuntimeError(f"ffmpeg 변환 실패: {proc.stderr.decode('utf-8', errors='ignore')}")

        recognizer = sr.Recognizer()
        with sr.AudioFile(wav_path) as source:
            audio_data = recognizer.record(source)

        return recognizer.recognize_google(audio_data, language="ko-KR").strip()


def approve_member(chat_id: str, nickname: str, admin_user_id: str) -> int:
    with auth_lock:
        latest = load_auth_store()
        auth_store.clear()
        auth_store.update(latest)

        room_list = auth_store.setdefault(chat_id, [])
        room_list.append({
            "name": nickname,
            "approved_by": admin_user_id,
            "approved_at": get_now_kst().strftime("%H:%M:%S"),
        })
        save_auth_store(auth_store)
        return len(room_list)


def get_approved_list(chat_id: str) -> list[dict]:
    with auth_lock:
        latest = load_auth_store()
        auth_store.clear()
        auth_store.update(latest)
        items = auth_store.get(chat_id, [])
        return items if isinstance(items, list) else []


def reset_approved_list(chat_id: str) -> int:
    with auth_lock:
        latest = load_auth_store()
        auth_store.clear()
        auth_store.update(latest)
        items = auth_store.get(chat_id, [])
        count = len(items) if isinstance(items, list) else 0
        auth_store[chat_id] = []
        save_auth_store(auth_store)
        return count


def reply_messages(reply_token: str, messages: list[TextMessage]):
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=messages,
            )
        )


def reply_text(reply_token: str, text: str):
    reply_messages(reply_token, [TextMessage(text=text)])


@app.route("/", methods=["GET"])
def health_check():
    return "Auth Room Bot is running.", 200


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)

    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        logger.warning("[WEBHOOK] InvalidSignatureError in auth_room_bot")
        abort(400)

    return "OK"


@handler.add(MemberJoinedEvent)
def handle_member_joined(event):
    reply_text(event.reply_token, AUTH_WELCOME_MESSAGE)


@handler.add(MemberLeftEvent)
def handle_member_left(event):
    left_members = getattr(event.left, "members", []) or []
    left_ids = [
        getattr(m, "user_id", None)
        for m in left_members
        if getattr(m, "user_id", None)
    ]
    logger.info("[AUTH_LEAVE] left_ids=%s", left_ids)


@handler.add(MessageEvent, message=AudioMessageContent)
def handle_audio_message(event):
    source = event.source
    user_id = getattr(source, "user_id", None) or ""
    message_id = getattr(event.message, "id", "")
    now_kst = get_now_kst()

    try:
        transcript = transcribe_line_audio(message_id)
    except Exception as e:
        logger.error("[STT] audio transcription failed msg_id=%s err=%s", message_id, e)
        reply_text(
            event.reply_token,
            "⚠️ 음성 파일을 인식하지 못했습니다. 오늘 날짜와 현재 시간을 말해 다시 녹음해 주세요.",
        )
        return

    logger.info("[STT] user_id=%s now=%s transcript='%s'", user_id, now_kst.isoformat(), transcript)

    passed, reason = verify_spoken_date_and_time(transcript, now_kst=now_kst)
    if not passed:
        reply_text(
            event.reply_token,
            f"❌ 음성 인증 실패: {reason}\n오늘 날짜({now_kst.month}월 {now_kst.day}일)와 현재 시간(±1분)을 포함해 다시 녹음해 주세요.",
        )
        return

    with profile_lock:
        prof = dict(collected_profiles.get(user_id, {}))

    age_or_year = prof.get("age_or_year") or ""
    if age_or_year and not is_allowed_birth_year(age_or_year, now_kst=now_kst):
        reply_text(event.reply_token, AGE_RESTRICTED_MESSAGE)
        return

    mark_voice_verified(user_id, now_kst)
    reply_text(
        event.reply_token,
        "🎙️ 음성 인증이 확인되었습니다! 이제 나이 인증 사진을 보내주시면 인증이 완료됩니다.",
    )


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_image_message(event):
    source = event.source
    source_type = getattr(source, "type", None)
    is_direct_chat = source_type == "user"
    chat_id = get_chat_id(source)
    user_id = getattr(source, "user_id", None) or ""
    now_kst = get_now_kst()

    if not has_valid_voice_verified(user_id, now_kst):
        if is_direct_chat:
            reply_text(
                event.reply_token,
                "⚠️ 음성 인증이 먼저 필요합니다. 오늘 날짜와 현재 시간을 녹음해 보낸 뒤 사진을 보내주세요.",
            )
        return

    with profile_lock:
        prof = dict(collected_profiles.get(user_id, {}))

    age_or_year = prof.get("age_or_year") or ""
    if age_or_year and not is_allowed_birth_year(age_or_year, now_kst=now_kst):
        consume_voice_verified(user_id)
        reply_text(event.reply_token, AGE_RESTRICTED_MESSAGE)
        return

    consume_voice_verified(user_id)
    generated_nick = build_formatted_nickname(
        nickname=prof.get("nickname") or "멤버",
        gender=prof.get("gender") or "",
        age_or_year=age_or_year,
        companion=bool(prof.get("companion")),
        now_kst=now_kst,
    )
    approve_member(chat_id, generated_nick, user_id or "voice_photo_auto")

    reply_messages(
        event.reply_token,
        [
            TextMessage(text=AUTH_COMPLETE_MESSAGE),
            TextMessage(text=generated_nick),
        ],
    )


@handler.add(MessageEvent, message=TextMessageContent)
def handle_message(event):
    text = event.message.text.strip()
    source = event.source
    source_type = getattr(source, "type", None)
    is_direct_chat = source_type == "user"
    chat_id = get_chat_id(source)
    user_id = getattr(source, "user_id", None) or ""
    admin_user = is_admin(user_id)

    if text in MY_ID_TRIGGERS:
        if not is_direct_chat:
            return
        if user_id:
            reply_text(event.reply_token, f"🆔 내 LINE user_id:\n{user_id}")
        else:
            reply_text(
                event.reply_token,
                "user_id를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.",
            )
        return

    if text == "/닉네임" or text.startswith("/닉네임 "):
        raw_gen_input = text[4:].strip()
        if not raw_gen_input:
            reply_text(
                event.reply_token,
                "사용법: /닉네임 닉네임 성별 나이(년생) [동반(남성 전용)]\n예: /닉네임 하나 남 22 동반",
            )
            return
        created = generate_nickname_from_input(raw_gen_input, now_kst=get_now_kst())
        if not created:
            reply_text(
                event.reply_token,
                "형식이 올바르지 않습니다. 예: /닉네임 하나 남 22 동반",
            )
            return
        reply_text(event.reply_token, created)
        return

    if text == "/승인" or text.startswith("/승인 "):
        if not admin_user:
            reply_text(event.reply_token, ADMIN_ONLY_MESSAGE)
            return

        raw_target = text[3:].strip()
        tokens = [t.strip() for t in raw_target.split() if t.strip()]
        if not tokens:
            reply_text(event.reply_token, "사용법: /승인 두글자닉네임 [동반]\n예: /승인 하나 동반")
            return

        companion_override = False
        if len(tokens) >= 2 and _parse_companion_value(tokens[-1]):
            companion_override = True
            raw_nick_part = " ".join(tokens[:-1])
        else:
            raw_nick_part = " ".join(tokens)

        two_char_nick = extract_two_char_nick(raw_nick_part)
        if not two_char_nick:
            reply_text(event.reply_token, "사용법: /승인 두글자닉네임 [동반]\n예: /승인 하나 동반")
            return

        prof = find_collected_profile_by_nick(two_char_nick)
        if not prof or not prof.get("complete"):
            reply_text(
                event.reply_token,
                f"⚠️ '{two_char_nick}'의 인증서 정보가 수집되지 않았습니다.\n인증서를 먼저 받아 정보를 수집한 뒤 /승인 {two_char_nick}을 사용해 주세요.",
            )
            return

        age_or_year = prof.get("age_or_year") or ""
        if age_or_year and not is_allowed_birth_year(age_or_year, now_kst=get_now_kst()):
            reply_text(event.reply_token, AGE_RESTRICTED_MESSAGE)
            return

        formatted_nick = build_formatted_nickname(
            nickname=two_char_nick,
            gender=prof.get("gender") or "",
            age_or_year=age_or_year,
            companion=companion_override or bool(prof.get("companion")),
            now_kst=get_now_kst(),
        )
        approve_member(chat_id, formatted_nick, user_id)
        reply_messages(
            event.reply_token,
            [
                TextMessage(text=AUTH_COMPLETE_MESSAGE),
                TextMessage(text=formatted_nick),
            ],
        )
        return

    if text in STATUS_TRIGGERS:
        if not is_direct_chat and not admin_user:
            reply_text(event.reply_token, ADMIN_ONLY_MESSAGE)
            return
        items = get_approved_list(chat_id)
        if not items:
            reply_text(event.reply_token, "📋 오늘 인증 승인된 멤버가 없습니다.")
            return
        lines = [f"📋 오늘 인증 승인 현황 ({len(items)}명)\n"]
        for idx, item in enumerate(items, start=1):
            lines.append(
                f"{idx}. {item.get('name', '멤버')} ({item.get('approved_at', '')})"
            )
        reply_text(event.reply_token, "\n".join(lines))
        return

    if text in RESET_TRIGGERS:
        if not admin_user:
            reply_text(event.reply_token, ADMIN_ONLY_MESSAGE)
            return
        removed = reset_approved_list(chat_id)
        reply_text(
            event.reply_token,
            f"🗑️ 오늘 인증 승인 기록이 초기화되었습니다. ({removed}건 삭제)",
        )
        return

    detected, allowed = update_collected_info(user_id, text)
    if detected:
        if not allowed:
            reply_text(event.reply_token, AGE_RESTRICTED_MESSAGE)
            return
        reply_text(event.reply_token, GENDER_AGE_AUTH_MESSAGE)
        return

    standalone_nick = generate_nickname_from_input(text, now_kst=get_now_kst())
    if standalone_nick:
        reply_text(event.reply_token, standalone_nick)


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
