from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import threading
import urllib.request
from typing import Any
from urllib.error import HTTPError, URLError

from .collectors import (
    CollectorError,
    ERP_ROOT,
    POWERSHELL,
    _decode_output,
    _json_from_output,
    _ozon_seller_request,
    _run,
)
from .credentials import (
    has_gemini_api_key,
    load_gemini_api_key,
    resolve_credential_path,
    save_gemini_api_key,
)
from .db import connect, rows_to_dicts, transaction, utc_now
from .runtime import collector_environment


_INTERACTION_LOCK = threading.Lock()

SUPPORTED_CS_PLATFORMS = ("wb", "ozon")
DEFAULT_CS_CONFIG: dict[str, Any] = {
    "enabled": True,
    "interval_minutes": 60,
    "dry_run": True,
    "model": "gemini-2.5-flash",
    "proxy_url": "",
    "min_confidence": 0.85,
    "auto_template_5star_empty": True,
    "store_policies": {},
}

_FIVE_STAR_EMPTY_TEMPLATES: tuple[tuple[str, str], ...] = (
    (
        "Огромное спасибо за ваши 5 звёзд — такая оценка сразу поднимает настроение всей нашей команде! 😊✨ "
        "Нам безумно приятно, что покупка оправдала ожидания и попала в самое сердце. "
        "Пусть товар радует вас каждый день и служит долго и с удовольствием! "
        "Добавляйте наш магазин в избранное ❤️ — у нас регулярно появляются классные новинки, будем очень рады видеть вас снова!",
        "非常感谢您的5星好评，看到这份认可，我们整个团队的心情瞬间都被点亮啦！😊✨ "
        "很开心这次购物正合您心意，愿这件好物每天都能陪伴您、给生活带来满满舒心与快乐！"
        "欢迎把我们店铺加入收藏 ❤️，店内经常上新宝藏好物，超期待下次再见到您！",
    ),
    (
        "Спасибо от всей души за максимальную оценку! 🌟💛 "
        "Для нас каждая пятёрка — это лучшая награда и знак, что мы стараемся не зря. "
        "Очень рады, что покупка принесла вам приятные эмоции! "
        "Если будет минутка, заглядывайте к нам в каталог снова — мы бережно подбираем полезные и уютные вещи, "
        "чтобы каждая посылка ощущалась как маленький подарок 🎁✨",
        "发自内心感谢您的满分好评！🌟💛 "
        "每一颗五星对我们来说都是最好的鼓励，说明我们的用心没有白费。"
        "特别开心这次购物给您带来了好心情！有空欢迎常来逛逛我们的店铺，"
        "我们用心挑选每一件实用又暖心的好物，希望您的每一次拆箱都像拆礼物一样开心 🎁✨",
    ),
    (
        "Ура, 5 звёзд! 🎉😊 Благодарим вас за высокую оценку и доверие к нашему магазину — вы сделали наш день ещё ярче! "
        "Пусть покупка радует вас с первого дня, дарит комфорт и отличное настроение. "
        "Сохраняйте нас в избранное, чтобы не пропустить свежие поступления и приятные находки — "
        "ждём вас снова за новыми впечатлениями! 💛✨",
        "哇，收到5星好评太开心啦！🎉😊 感谢您的高度认可与信任，您的肯定让我们今天元气满满！"
        "祝这件宝贝从第一天起就带给您舒心和好心情。"
        "记得收藏我们的小店，不错过每一次上新和惊喜好物，期待再次为您服务！💛✨",
    ),
    (
        "Большое спасибо за блестящие 5 звёзд! ✨💛 Даже без слов ваша оценка говорит о многом — "
        "мы искренне рады, что выбор оказался удачным и порадовал вас. "
        "Желаем, чтобы покупка служила долго, приносила пользу и вызывала улыбку каждый день 😊 "
        "Заглядывайте в наш магазин почаще — будем рады порадовать вас снова!",
        "非常感谢您送上的闪亮5星！✨💛 哪怕没有文字，这份满分也已经说明一切——"
        "真心替您开心选到了称心如意的宝贝！愿它长久陪伴您，每天都带来实用与好心情 😊 "
        "欢迎常来小店逛逛，期待下次继续为您带来惊喜！",
    ),
    (
        "Как же приятно видеть ваши 5 звёзд! 🥰🌟 Спасибо за доверие и за то, что выбрали именно нас. "
        "Мы с большой заботой готовим каждый заказ, и ваша высокая оценка — главный повод улыбнуться всей команде! "
        "Пусть покупка приносит только радость и уют, а если захочется поделиться фото или впечатлениями — "
        "мы всегда с удовольствием почитаем. До новых встреч! ✨",
        "看到您的5星好评真的太幸福啦！🥰🌟 感谢您的信任与选择，我们对每一份订单都倾注了满满用心，"
        "您的认可就是让整个团队笑开花的最好礼物！祝使用开心舒心，"
        "如果有空欢迎分享美图或使用感受，我们超爱看大家的反馈！期待下次再见 ✨",
    ),
    (
        "Искренне благодарим за высшую оценку! 🌟😊 "
        "Ваша пятёрка — настоящее вдохновение для нас и лучший ориентир для других покупателей, которые только присматриваются к товару. "
        "Пусть покупка радует вас каждый день, а настроение всегда остаётся на высоте! "
        "Добавляйте наш бренд в избранное ❤️ и приходите за новыми приятными покупками!",
        "衷心感谢您的最高评价！🌟😊 您的5星不仅给了我们满满动力，也是其他正在观望的顾客最放心的参考。"
        "愿这件好物每天都能让您心情美美哒！欢迎把我们品牌加入收藏 ❤️，期待您常来挑选更多心仪好物！",
    ),
)

_FOUR_STAR_EMPTY_TEMPLATES: tuple[tuple[str, str], ...] = (
    (
        "Большое спасибо за ваш выбор и хорошую оценку 4 звезды! 😊✨ "
        "Мы очень ценим каждого покупателя и всегда стремимся к твёрдой пятёрке. "
        "Если вдруг чего-то самую малость не хватило до идеала — будем очень благодарны за любую подсказку в будущем, "
        "ведь именно ваши впечатления помогают нам становиться ещё лучше! "
        "Пусть покупка радует вас каждый день, ждём вас снова! 💛",
        "非常感谢您的选择与4星好评！😊✨ 我们十分珍惜每一位顾客，也一直在朝着满分5星努力。"
        "如果使用中有任何哪怕一点点可以做得更好的地方，随时欢迎告诉我们，您的宝贵感受就是我们进步的动力！"
        "祝使用愉快，期待再次光临！💛",
    ),
    (
        "Благодарим вас за доверие и оценку 4 звезды! 🌟😊 Рады, что покупка в целом оставила приятное впечатление. "
        "Наша команда постоянно работает над качеством и сервисом, чтобы в следующий раз вы смело поставили все 5 звёзд! "
        "Желаем комфортного пользования и отличного настроения — добавляйте наш магазин в избранное ❤️ и заглядывайте за новинками!",
        "感谢您的信任与4星认可！🌟😊 很高兴这次购物总体给您留下了不错的体验。"
        "我们团队会不断打磨品质与服务，争取下次让您毫不犹豫地打出满分5星！"
        "祝您使用舒心、天天好心情，欢迎收藏店铺 ❤️ 常来看看新品！",
    ),
    (
        "Спасибо за вашу оценку и заказ в нашем магазине! 😊💛 "
        "4 звезды — это отличный результат и одновременно стимул для нас стать ещё лучше. "
        "Надеемся, что покупка будет приносить вам пользу и радость каждый день! "
        "Будем очень рады видеть вас снова и постараемся удивить на все 5 из 5 ✨",
        "感谢您在本店下单并给出4星评价！😊💛 这既是对我们的肯定，也激励着我们把细节做得更出色。"
        "希望这件商品每天都能为您带来便利与开心！非常期待您的再次光临，下次一定努力让您满意打满分 ✨",
    ),
    (
        "Искренне благодарим за покупку и оценку 4 звезды! ✨😊 "
        "Нам важно, чтобы каждый заказ дарил только тёплые эмоции, поэтому мы всегда прислушиваемся к покупателям "
        "и шаг за шагом улучшаем ассортимент. Желаем вам приятного пользования и побольше поводов для улыбки! "
        "Будем рады новым встречам в нашем магазине 💛",
        "衷心感谢您的购买与4星评价！✨😊 我们希望每一份订单都能带来温暖体验，"
        "也一直在认真倾听顾客心声、持续优化商品。祝您使用愉快、每天笑口常开！欢迎随时再来小店逛逛 💛",
    ),
)

_GENERIC_AUTHOR_NAMES = frozenset(
    {
        "пользователь",
        "покупатель",
        "аноним",
        "гость",
        "клиент",
        "user",
        "buyer",
        "customer",
        "anonymous",
        "guest",
    }
)


def _friendly_author_name(raw_name: Any) -> str:
    text = str(raw_name or "").strip()
    if not text or len(text) < 2 or len(text) > 32:
        return ""
    first = text.split()[0].strip(",.!?;:()[]\"'")
    if len(first) < 2 or len(first) > 20:
        return ""
    if first.lower() in _GENERIC_AUTHOR_NAMES:
        return ""
    if not re.fullmatch(r"[A-Za-zА-Яа-яЁё]+(?:-[A-Za-zА-Яа-яЁё]+)?", first):
        return ""
    return first[:1].upper() + first[1:]


def _render_empty_review_template(item: dict[str, Any], rating: int) -> tuple[str, str]:
    digest = int(
        hashlib.md5(str(item.get("external_id") or "").encode("utf-8")).hexdigest(),
        16,
    )
    pool = _FIVE_STAR_EMPTY_TEMPLATES if int(rating) >= 5 else _FOUR_STAR_EMPTY_TEMPLATES
    body_ru, body_zh = pool[digest % len(pool)]
    greeting_base = "Здравствуйте" if (digest // 7) % 2 == 0 else "Добрый день"
    author = _friendly_author_name(item.get("author_name"))
    if author:
        return f"{greeting_base}, {author}! {body_ru}", f"{author} 您好！{body_zh}"
    return f"{greeting_base}! {body_ru}", f"您好！{body_zh}"

# High-risk keywords (Russian + Chinese) that must ALWAYS route to pending_review
_RISK_KEYWORDS = (
    "сломал",
    "сломан",
    "брак",
    "дефект",
    "возврат",
    "верните",
    "не хватает",
    "недокомплект",
    "не положили",
    "прислали не то",
    "другой цвет",
    "другой товар",
    "обман",
    "подделк",
    "грязн",
    "порван",
    "разбит",
    "трещин",
    "царапин",
    "не работает",
    "свяжитесь",
    "связаться",
    "претенз",
    "жалоб",
    "ужас",
    "отвратительн",
    "破损",
    "坏了",
    "少件",
    "缺件",
    "退款",
    "发错",
)

# Spec / usage / dimensions keywords that force pending_spec when AI is unavailable or unsure
_SPEC_KEYWORDS = (
    "размер",
    "ширин",
    "высот",
    "длин",
    "глубин",
    "вес",
    "нагрузк",
    "выдержива",
    "кг",
    "см",
    "мм",
    "материал",
    "ткань",
    "состав",
    "возраст",
    "месяц",
    "подойдет",
    "подойдёт",
    "совместим",
    "комплект",
    "входит ли",
    "есть ли",
    "можно ли",
    "как собра",
    "инструкц",
    "матрас",
    "москитн",
    "качан",
    "разборн",
    "складн",
    "尺寸",
    "重量",
    "承重",
    "材质",
    "用途",
    "适用",
)


def default_store_policy(platform: str) -> dict[str, bool]:
    # By default enable fetching for WB and Ozon, while keeping auto-reply OFF per store
    # so the user explicitly opts in per store (e.g. WB stores first).
    return {
        "fetch_enabled": platform in SUPPORTED_CS_PLATFORMS,
        "auto_reply_reviews": False,
        "auto_reply_questions": False,
    }


def validate_cs_config(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("评价与提问配置格式不正确")
    merged = {**DEFAULT_CS_CONFIG, **value}
    merged["enabled"] = bool(merged.get("enabled", True))
    merged["dry_run"] = bool(merged.get("dry_run", True))
    merged["auto_template_5star_empty"] = bool(
        merged.get("auto_template_5star_empty", True)
    )
    try:
        interval = int(merged.get("interval_minutes") or 60)
    except (TypeError, ValueError) as exc:
        raise ValueError("自动抓取间隔必须是整数分钟") from exc
    if interval < 15 or interval > 1440:
        raise ValueError("自动抓取间隔必须在 15 到 1440 分钟之间")
    merged["interval_minutes"] = interval

    try:
        conf = float(merged.get("min_confidence") or 0.85)
    except (TypeError, ValueError) as exc:
        raise ValueError("AI 最低置信度必须是数字") from exc
    if conf < 0.5 or conf > 1.0:
        raise ValueError("AI 最低置信度必须在 0.50 到 1.00 之间")
    merged["min_confidence"] = round(conf, 2)

    model = str(merged.get("model") or "gemini-2.5-flash").strip()
    if not model or not re.fullmatch(r"[A-Za-z0-9._-]+", model):
        raise ValueError("Gemini 模型名称格式不正确")
    merged["model"] = model
    merged["proxy_url"] = str(merged.get("proxy_url") or "").strip()

    raw_policies = merged.get("store_policies") or {}
    if not isinstance(raw_policies, dict):
        raise ValueError("店铺自动回复策略格式不正确")
    clean_policies: dict[str, dict[str, bool]] = {}
    for key, policy in raw_policies.items():
        if not str(key).isdigit() or not isinstance(policy, dict):
            continue
        clean_policies[str(key)] = {
            "fetch_enabled": bool(policy.get("fetch_enabled", True)),
            "auto_reply_reviews": bool(policy.get("auto_reply_reviews", False)),
            "auto_reply_questions": bool(policy.get("auto_reply_questions", False)),
        }
    merged["store_policies"] = clean_policies
    # Never store plaintext key inside settings JSON
    merged.pop("gemini_api_key", None)
    return merged


def read_cs_config(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    if conn is None:
        with connect() as local_conn:
            return read_cs_config(local_conn)
    row = conn.execute(
        "SELECT value_json FROM settings WHERE key='customer_service'"
    ).fetchone()
    if not row:
        return dict(DEFAULT_CS_CONFIG)
    try:
        stored = json.loads(row["value_json"])
    except (TypeError, json.JSONDecodeError):
        return dict(DEFAULT_CS_CONFIG)
    if not isinstance(stored, dict):
        return dict(DEFAULT_CS_CONFIG)
    return {**DEFAULT_CS_CONFIG, **stored}


def save_cs_config(
    config: dict[str, Any], *, gemini_api_key: str | None = None
) -> dict[str, Any]:
    if gemini_api_key is not None and str(gemini_api_key).strip():
        save_gemini_api_key(str(gemini_api_key).strip())
    with connect() as conn:
        current = read_cs_config(conn)
    merged_policies = dict(current.get("store_policies") or {})
    if isinstance(config.get("store_policies"), dict):
        for k, v in config["store_policies"].items():
            merged_policies[str(k)] = v
    merged = {**current, **config, "store_policies": merged_policies}
    validated = validate_cs_config(merged)
    with transaction() as conn:
        conn.execute(
            """INSERT INTO settings(key,value_json,updated_at)
               VALUES('customer_service',?,CURRENT_TIMESTAMP)
               ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                                              updated_at=CURRENT_TIMESTAMP""",
            (json.dumps(validated, ensure_ascii=False),),
        )
    return validated


def effective_store_policy(
    config: dict[str, Any], account_id: int, platform: str
) -> dict[str, bool]:
    base = default_store_policy(platform)
    stored = (config.get("store_policies") or {}).get(str(account_id))
    if isinstance(stored, dict):
        return {
            "fetch_enabled": bool(stored.get("fetch_enabled", base["fetch_enabled"])),
            "auto_reply_reviews": bool(
                stored.get("auto_reply_reviews", base["auto_reply_reviews"])
            ),
            "auto_reply_questions": bool(
                stored.get("auto_reply_questions", base["auto_reply_questions"])
            ),
        }
    return base


def _build_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    if proxy_url:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    return urllib.request.build_opener()


def _gemini_generate_json(
    prompt: str,
    *,
    api_key: str,
    model: str,
    proxy_url: str = "",
    timeout: int = 45,
    temperature: float = 0.2,
) -> Any:
    import time

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
        },
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    opener = _build_opener(proxy_url)

    # Retry transient 429/5xx spikes and fall back across flash models if primary model is overloaded or deprecated
    candidates_models = [model]
    for fallback in ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-flash-latest"):
        if fallback not in candidates_models:
            candidates_models.append(fallback)

    last_exc: Exception | None = None
    body: dict[str, Any] | None = None
    for current_model in candidates_models:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{current_model}:generateContent?key={api_key}"
        )
        for attempt in range(2):
            request = urllib.request.Request(
                url,
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "QuanJuDaERP/1.0",
                },
            )
            try:
                with opener.open(request, timeout=timeout) as response:
                    body = json.loads(response.read().decode("utf-8"))
                break
            except HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
                if exc.code == 400 and "user location is not supported" in detail.lower():
                    raise RuntimeError(
                        "Gemini 拒绝当前代理地区（香港/俄罗斯等节点不支持，请切换美国/新加坡/日本/台湾节点）"
                    ) from exc
                last_exc = RuntimeError(f"Gemini HTTP {exc.code}: {detail}")
                if exc.code == 404:
                    break  # deprecated/unavailable model -> try next fallback
                if exc.code in {429, 500, 502, 503, 504}:
                    if attempt == 0:
                        time.sleep(2)
                        continue
                    break  # try fallback model
                raise last_exc from exc
            except (URLError, TimeoutError) as exc:
                last_exc = RuntimeError(f"无法连接 Gemini API（请检查代理设置）：{exc}")
                if attempt == 0:
                    time.sleep(2)
                    continue
                raise last_exc from exc
        if body is not None:
            break

    if body is None:
        raise last_exc or RuntimeError("Gemini 调用失败")

    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini 未返回候选结果")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = "".join(str(part.get("text") or "") for part in parts).strip()
    if not text:
        raise RuntimeError("Gemini 返回内容为空")
    # Strip markdown code fences if present
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    return json.loads(text)


def _combined_text(item: dict[str, Any]) -> str:
    parts = [
        str(item.get("original_text") or "").strip(),
        str(item.get("pros_text") or "").strip(),
        str(item.get("cons_text") or "").strip(),
    ]
    return "\n".join(p for p in parts if p)


def _rule_precheck(
    item: dict[str, Any], *, auto_template_5star_empty: bool = True
) -> dict[str, Any] | None:
    """Deterministic safety filter before calling AI."""
    item_type = str(item.get("item_type") or "")
    rating = item.get("rating")
    text = _combined_text(item)
    lowered = text.lower()
    cons_text = str(item.get("cons_text") or "").strip()

    is_high_star_review = (
        item_type == "review" and rating is not None and int(rating) >= 4
    )

    if item_type == "review" and rating is not None and int(rating) <= 3:
        return {
            "ai_category": "pending_risk",
            "ai_confidence": 1.0,
            "ai_reason": f"中差评（{rating}星），规则强制转入待定人工处理",
            "needs_ai_draft": True,
        }

    # 4-5 star reviews auto-reply per rule; risk keywords only block 1-3 star reviews and questions.
    if not is_high_star_review:
        for kw in _RISK_KEYWORDS:
            if kw in lowered:
                return {
                    "ai_category": "pending_risk",
                    "ai_confidence": 1.0,
                    "ai_reason": f"包含售后/客诉敏感词「{kw}」，规则强制转入待定",
                    "needs_ai_draft": True,
                }

    if is_high_star_review and not text and not cons_text:
        if auto_template_5star_empty:
            star_num = 5 if int(rating) == 5 else 4
            template_ru, template_zh = _render_empty_review_template(item, star_num)
            if star_num == 5:
                return {
                    "ai_category": "auto_praise",
                    "ai_confidence": 1.0,
                    "ai_reason": "5星无文字纯好评，命中本地暖心互动模板（零AI消耗）",
                    "zh_translation": "（买家给出5星好评，未填写文字）",
                    "ai_draft_ru": template_ru,
                    "ai_draft_zh": template_zh,
                    "needs_ai_draft": False,
                }
            return {
                "ai_category": "auto_praise",
                "ai_confidence": 1.0,
                "ai_reason": "4星无文字评价，命中本地暖心互动模板（零AI消耗）",
                "zh_translation": "（买家给出4星评价，未填写文字）",
                "ai_draft_ru": template_ru,
                "ai_draft_zh": template_zh,
                "needs_ai_draft": False,
            }

    return None


def _heuristic_fallback(item: dict[str, Any], reason_prefix: str) -> dict[str, Any]:
    """Safe fallback when Gemini API key is missing or temporarily unreachable."""
    text = _combined_text(item)
    lowered = text.lower()
    if item.get("item_type") == "question":
        return {
            "ai_category": "pending_spec",
            "ai_confidence": 0.0,
            "ai_reason": f"{reason_prefix}；买家提问默认转入待定人工处理",
            "zh_translation": "",
            "ai_draft_ru": "",
            "ai_draft_zh": "",
        }
    for kw in _SPEC_KEYWORDS:
        if kw in lowered:
            return {
                "ai_category": "pending_spec",
                "ai_confidence": 0.0,
                "ai_reason": f"{reason_prefix}；检测到产品参数词「{kw}」，转入待定",
                "zh_translation": "",
                "ai_draft_ru": "",
                "ai_draft_zh": "",
            }
    return {
        "ai_category": "pending_risk",
        "ai_confidence": 0.0,
        "ai_reason": f"{reason_prefix}；未能完成AI研判，安全转入待定",
        "zh_translation": "",
        "ai_draft_ru": "",
        "ai_draft_zh": "",
    }


def classify_batch_with_gemini(
    items: list[dict[str, Any]],
    *,
    api_key: str,
    model: str,
    proxy_url: str = "",
) -> dict[int, dict[str, Any]]:
    """Classify up to 10 reviews/questions in a single Gemini structured-JSON request."""
    if not items:
        return {}
    compact_inputs = []
    for item in items:
        compact_inputs.append(
            {
                "id": int(item["id"]),
                "platform": str(item.get("platform") or ""),
                "type": item["item_type"],
                "rating": item.get("rating"),
                "author": _friendly_author_name(item.get("author_name")),
                "product_ru": str(item.get("product_name") or "")[:160],
                "product_zh": str(item.get("chinese_name") or "")[:100],
                "product": item.get("chinese_name") or item.get("product_name") or item.get("platform_sku") or "",
                "text": str(item.get("original_text") or "")[:600],
                "pros": str(item.get("pros_text") or "")[:300],
                "cons": str(item.get("cons_text") or "")[:300],
            }
        )
    prompt = (
        "你是俄罗斯跨境电商平台（Wildberries / Ozon）深受买家喜爱的宝藏店铺俄语客服主管，也是一位很懂店铺口碑运营的文案高手。\n"
        "请对以下买家评价/提问逐条进行分类、翻译，并写出温暖、生动、丰满、有互动感的地道俄语回复——"
        "不仅让留评的买家读了开心，更要让后面逛评论区的潜在顾客一看就觉得这家店亲切靠谱、心情愉悦，忍不住想逛店下单！\n\n"
        "【严格分类标准（category 只能取以下 4 个值之一）】\n"
        "1. auto_praise：凡是 4星或5星评价（type=review 且 rating>=4），无论是否包含轻微建议、细节反馈或小吐槽，一律归为 auto_praise，并必须给出高情商、生动暖心的俄语回复。\n"
        "2. auto_general：凡是不涉及未标明具体尺寸/数值/配件细节、且无售后争议的买家提问（type=question），以及常规礼貌互动、物流包装咨询或通用感谢，一律优先归为 auto_general 自动回复！例如：\n"
        "   - 日常使用体验、使用方式建议、通用常识问题（如“别人听得到音乐吗？”、“能贴在硅胶壳上吗？”、“好用/耐用吗？”、“怎么清洁保养？”、“送礼合适吗？”）；\n"
        "   - 商品俄语标题（product_ru）或中文名（product_zh）里已经明确写出的属性或常识性适配问题（如标题写了 Type-C 耳机，问“适合 iPhone 15 / Type-C 手机吗？”；标题写了 100×30 см，问尺寸；标题写了 с качанием，问能否摇晃等）；\n"
        "   - 常规物流/包装/赞美/问候类提问。\n"
        "3. pending_spec：仅当买家提问（type=question）或 1-3星评价明确询问商品标题中未写明、必须核实实物或详情页才能准确回答的具体参数时，才归为此类：例如具体未标明的长宽高/直径/接口毫米数、具体重量或最大承重公斤数、精确适用月龄/身高数值、标题未写明的结构有无或配件数量（如“有没有底？”、“含几块电池？”）、特定软件/APP 名称或具体补货/发货时间。不要把常规使用体验或标题已有常识信息误拦为 pending_spec！\n"
        "4. pending_risk：1-3星中差评，或买家提问中涉及质量/破损/少件/发错/退换货/物流异常/投诉/要求打折退款/要求私下联系卖家等售后争议内容，一律归为此类。\n\n"
        "【俄语回复（draft_ru）创作要求 — 非常重要！】\n"
        "1. 丰满度与字数（针对 auto_praise / auto_general）：\n"
        "   - 好评回复（auto_praise）控制在 280～520 个俄语字符（约 4～6 句自然流畅的话），严禁敷衍地只写干巴巴的两三句套话（如只写“Спасибо за отзыв! Ждём вас снова!”）。\n"
        "   - 常规提问自动回复（auto_general）控制在 200～420 个俄语字符（约 3～5 句），先热情友好地直接解答买家关切，再自然补充一句贴心使用小贴士或欢迎继续咨询与下单的互动语；严禁在 auto_general 回复里出现方括号占位符（如 [уточнить]）或“我们去核实后再回复（уточним информацию и вернёмся）”之类拖延套话！\n"
        "   - 同一批次多条回复的句式、开头、祝福语必须有明显变化，绝不千篇一律。\n"
        "2. 精准接梗与真诚互动：\n"
        "   - 若 author 字段不为空，开头自然亲切地称呼对方（例如 `Здравствуйте, Анна!` 或 `Добрый день, Ольга!`）。\n"
        "   - 一定要紧扣买家原文（text / pros / cons）提到的具体细节回应！例如买家夸猫咪喜欢、提到给毛孩子当节日礼物、夸宝宝睡得香、夸性价比高、夸颜值/包装等，要顺着话题轻松俏皮地接住并延展互动，让买家觉得回复是专门为 TA 写的真人走心回复。\n"
        "   - 结合商品俄语名（product_ru）自然送出贴合品类的专属祝福（如母婴类祝宝宝健康好梦，宠物类祝主子玩得开心、天天撒欢，家居健身类祝日常生活更轻松愉悦充满活力等）。\n"
        "3. 欢快氛围与种草引导：\n"
        "   - 恰当点缀 2～3 个温暖可爱的 Emoji（如 😊 ✨ 💛 🌟 🐾 🎉 ❤️，贴合品类与情绪，不要堆砌）。\n"
        "   - 结尾自然带出一句有互动感的软性邀请：如欢迎把店铺/品牌加入收藏（добавляйте наш магазин в избранное ❤️）、欢迎常来逛逛新品、或欢迎分享使用照片与趣事，让路过评论区的其他顾客也能感受到店铺的用心与好氛围。\n"
        "4. 4星或带轻微吐槽的好评：先真诚感谢高分肯定，对提到的小不足诚恳回应并感谢反馈帮助团队不断打磨细节，语气阳光积极、有担当，让其他买家看到也对店铺更放心。\n"
        "5. 严守底线：\n"
        "   - 绝不编造输入里没有的具体参数（尺寸、材质、承重、保修年限等），绝不私自承诺退款、补发、折扣或赠品。\n"
        "   - 若是 1-3 星中差评（pending_risk）或待核实参数的提问（pending_spec），回复草稿应诚恳、稳重、有温度，不强行幽默或滥用表情，方便人工修改后发送。\n\n"
        "请只返回一个 JSON 对象：{\"results\": [...]}，每项包含：\n"
        "- id (int，与输入一致)\n"
        "- category (\"auto_praise\"|\"auto_general\"|\"pending_spec\"|\"pending_risk\")\n"
        "- confidence (0.0 到 1.0 浮点数)\n"
        "- zh_translation (将买家原文+优缺点翻译为简洁准确的中文)\n"
        "- reason (简短中文分类原因，不超过30字)\n"
        "- draft_ru (生动、丰满、地道、有互动感的俄语客服回复，遵循以上全部要求)\n"
        "- draft_zh (draft_ru 对应的自然流畅中文翻译)\n\n"
        f"待处理数据：\n{json.dumps(compact_inputs, ensure_ascii=False)}"
    )
    parsed = _gemini_generate_json(
        prompt,
        api_key=api_key,
        model=model,
        proxy_url=proxy_url,
        timeout=60,
        temperature=0.65,
    )
    results_list = parsed.get("results") if isinstance(parsed, dict) else parsed
    if not isinstance(results_list, list):
        raise RuntimeError("Gemini 返回的分类结果不是列表")
    mapped: dict[int, dict[str, Any]] = {}
    allowed = {"auto_praise", "auto_general", "pending_spec", "pending_risk"}
    for entry in results_list:
        if not isinstance(entry, dict) or entry.get("id") is None:
            continue
        cat = str(entry.get("category") or "pending_risk").strip()
        if cat not in allowed:
            cat = "pending_risk"
        try:
            conf = max(0.0, min(1.0, float(entry.get("confidence") or 0.0)))
        except (TypeError, ValueError):
            conf = 0.0
        mapped[int(entry["id"])] = {
            "ai_category": cat,
            "ai_confidence": round(conf, 3),
            "zh_translation": str(entry.get("zh_translation") or "").strip(),
            "ai_reason": str(entry.get("reason") or "").strip()[:120],
            "ai_draft_ru": str(entry.get("draft_ru") or "").strip(),
            "ai_draft_zh": str(entry.get("draft_zh") or "").strip(),
        }
    return mapped


def translate_reply_to_russian(interaction_id: int, zh_text: str) -> dict[str, str]:
    """Translate a Chinese draft into polite, native Russian e-commerce customer service copy."""
    cleaned = str(zh_text or "").strip()
    if not cleaned:
        raise ValueError("请先输入中文回复内容")
    api_key = load_gemini_api_key()
    if not api_key:
        raise ValueError("请先在「评价与提问设置」中配置 Gemini API Key")
    with connect() as conn:
        config = read_cs_config(conn)
        row = conn.execute(
            """SELECT c.*, s.chinese_name FROM customer_interactions c
                 LEFT JOIN skus s ON s.id=c.sku_id WHERE c.id=?""",
            (interaction_id,),
        ).fetchone()
    if not row:
        raise ValueError("评价或提问记录不存在")
    prompt = (
        "你是俄罗斯电商平台（Wildberries / Ozon）深受顾客喜爱的专业俄语客服。"
        "请将运营提供的中文回复忠实、自然、有温度地润色并翻译为地道俄语客服回复："
        "保持亲切真诚、有互动感（好评场景可自然加入1～2个温和Emoji与暖心祝福，中差评/售后场景保持诚恳稳重），"
        "严禁添加原文没有承诺的商品参数、退款、补发或折扣承诺。\n"
        f"商品名称：{row['chinese_name'] or row['product_name'] or ''}\n"
        f"买家称呼：{_friendly_author_name(row['author_name'])}\n"
        f"买家原话（俄语）：{row['original_text'] or ''}\n"
        f"运营中文回复：{cleaned}\n\n"
        "请只返回 JSON：{\"reply_ru\": \"...\", \"reply_zh\": \"...\"}"
    )
    parsed = _gemini_generate_json(
        prompt,
        api_key=api_key,
        model=config.get("model") or "gemini-2.5-flash",
        proxy_url=config.get("proxy_url") or "",
        temperature=0.45,
    )
    reply_ru = str((parsed or {}).get("reply_ru") or "").strip()
    if not reply_ru:
        raise RuntimeError("Gemini 未生成有效的俄语回复")
    reply_zh = str((parsed or {}).get("reply_zh") or cleaned).strip()
    with transaction() as conn:
        conn.execute(
            """UPDATE customer_interactions
                  SET ai_draft_ru=?, ai_draft_zh=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?""",
            (reply_ru, reply_zh, interaction_id),
        )
    return {
        "reply_ru": reply_ru,
        "reply_zh": reply_zh,
    }


def _translate_reply_text_to_zh(
    reply_ru: str,
    *,
    api_key: str,
    model: str,
    proxy_url: str = "",
) -> str:
    cleaned = str(reply_ru or "").strip()
    if not cleaned:
        return ""
    prompt = (
        "你是俄罗斯跨境电商客服翻译。请将下面这段发给买家的俄语客服回复准确、自然地翻译成简体中文。\n"
        f"俄语回复：{cleaned}\n\n"
        "请只返回 JSON：{\"reply_zh\": \"...\"}"
    )
    parsed = _gemini_generate_json(
        prompt, api_key=api_key, model=model, proxy_url=proxy_url
    )
    return str((parsed or {}).get("reply_zh") or "").strip()


def translate_interaction_to_zh(
    interaction_id: int,
    *,
    reply_ru: str | None = None,
) -> dict[str, str]:
    """Translate buyer message (review/question) and/or reply content into Chinese."""
    api_key = load_gemini_api_key()
    if not api_key:
        raise ValueError("请先在「评价与提问设置」中配置 Gemini API Key")
    with connect() as conn:
        config = read_cs_config(conn)
        row = conn.execute(
            """SELECT c.*, s.chinese_name FROM customer_interactions c
                 LEFT JOIN skus s ON s.id=c.sku_id WHERE c.id=?""",
            (interaction_id,),
        ).fetchone()
    if not row:
        raise ValueError("评价或提问记录不存在")

    buyer_text = _combined_text(dict(row))
    target_reply = (
        str(reply_ru).strip()
        if reply_ru is not None
        else str(row["reply_text"] or row["ai_draft_ru"] or "").strip()
    )
    if not buyer_text and not target_reply:
        zh_buyer = "（买家未填写文字）"
        with transaction() as conn:
            conn.execute(
                "UPDATE customer_interactions SET zh_translation=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (zh_buyer, interaction_id),
            )
        return {"zh_translation": zh_buyer, "reply_zh": ""}

    prompt = (
        "你是俄罗斯跨境电商（Wildberries / Ozon）的专业俄中翻译。"
        "请将下面的买家原文（评价或提问，含优缺点）和商家俄语回复分别准确、自然地翻译成简体中文；"
        "若某项为空则对应返回空字符串。\n"
        f"商品：{row['chinese_name'] or row['product_name'] or row['platform_sku'] or ''}\n"
        f"买家原文：{buyer_text}\n"
        f"商家俄语回复：{target_reply}\n\n"
        "请只返回 JSON：{\"zh_translation\": \"...\", \"reply_zh\": \"...\"}"
    )
    parsed = _gemini_generate_json(
        prompt,
        api_key=api_key,
        model=str(config.get("model") or "gemini-2.5-flash"),
        proxy_url=str(config.get("proxy_url") or ""),
    )
    zh_translation = str((parsed or {}).get("zh_translation") or "").strip()
    if not zh_translation and not buyer_text:
        zh_translation = "（买家未填写文字）"
    reply_zh = str((parsed or {}).get("reply_zh") or "").strip()

    with transaction() as conn:
        updates: list[str] = []
        values: list[Any] = []
        if zh_translation:
            updates.append("zh_translation=?")
            values.append(zh_translation)
        if reply_zh:
            if row["status"] in {"auto_replied", "manual_replied"} and reply_ru is None:
                updates.append("reply_zh=?")
                values.append(reply_zh)
            else:
                updates.append("ai_draft_zh=?")
                values.append(reply_zh)
                if target_reply:
                    updates.append("ai_draft_ru=?")
                    values.append(target_reply)
        if updates:
            conn.execute(
                f"UPDATE customer_interactions SET {','.join(updates)}, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (*values, interaction_id),
            )
    return {
        "zh_translation": zh_translation or str(row["zh_translation"] or ""),
        "reply_zh": reply_zh or str(row["reply_zh"] or row["ai_draft_zh"] or ""),
    }


def _translate_replied_batch_to_zh(
    items: list[dict[str, Any]],
    *,
    api_key: str,
    model: str,
    proxy_url: str = "",
) -> dict[int, dict[str, str]]:
    if not items:
        return {}
    compact = [
        {
            "id": int(item["id"]),
            "buyer_text": _combined_text(item)[:600],
            "reply_text": str(item.get("reply_text") or "")[:600],
        }
        for item in items
    ]
    prompt = (
        "你是俄罗斯跨境电商（Wildberries / Ozon）的专业俄中翻译。"
        "请将以下每条记录的 buyer_text（买家评价/提问）和 reply_text（商家已发送回复）翻译成准确自然的简体中文。\n"
        "请只返回 JSON：{\"results\": [{\"id\": 1, \"zh_translation\": \"...\", \"reply_zh\": \"...\"}]}\n"
        f"待翻译数据：\n{json.dumps(compact, ensure_ascii=False)}"
    )
    parsed = _gemini_generate_json(
        prompt, api_key=api_key, model=model, proxy_url=proxy_url
    )
    results_list = parsed.get("results") if isinstance(parsed, dict) else parsed
    if not isinstance(results_list, list):
        raise RuntimeError("Gemini 返回的翻译结果不是列表")
    mapped: dict[int, dict[str, str]] = {}
    for entry in results_list:
        if not isinstance(entry, dict) or entry.get("id") is None:
            continue
        mapped[int(entry["id"])] = {
            "zh_translation": str(entry.get("zh_translation") or "").strip(),
            "reply_zh": str(entry.get("reply_zh") or "").strip(),
        }
    return mapped


def translate_missing_interactions(limit: int = 80) -> dict[str, Any]:
    """Batch-translate & classify existing interactions that lack Chinese translations."""
    api_key = load_gemini_api_key()
    if not api_key:
        raise ValueError("请先在「评价与提问设置」中配置 Gemini API Key")
    max_items = max(1, min(int(limit or 80), 200))
    with connect() as conn:
        config = read_cs_config(conn)
        pending_rows = rows_to_dicts(
            conn.execute(
                """SELECT c.*, s.chinese_name
                     FROM customer_interactions c
                     LEFT JOIN skus s ON s.id=c.sku_id
                    WHERE c.status IN ('new','pending_review','failed')
                      AND (
                        COALESCE(TRIM(c.zh_translation),'')=''
                        OR (COALESCE(TRIM(c.ai_draft_ru),'')<>'' AND COALESCE(TRIM(c.ai_draft_zh),'')='')
                      )
                    ORDER BY COALESCE(c.created_at_platform, c.fetched_at) DESC, c.id DESC
                    LIMIT ?""",
                (max_items,),
            ).fetchall()
        )
        replied_rows = rows_to_dicts(
            conn.execute(
                """SELECT c.*, s.chinese_name
                     FROM customer_interactions c
                     LEFT JOIN skus s ON s.id=c.sku_id
                    WHERE c.status IN ('auto_replied','manual_replied')
                      AND (
                        COALESCE(TRIM(c.zh_translation),'')=''
                        OR (COALESCE(TRIM(c.reply_text),'')<>'' AND COALESCE(TRIM(c.reply_zh),'')='')
                      )
                    ORDER BY COALESCE(c.replied_at, c.updated_at) DESC, c.id DESC
                    LIMIT ?""",
                (max_items,),
            ).fetchall()
        )

    model = str(config.get("model") or "gemini-2.5-flash")
    proxy_url = str(config.get("proxy_url") or "")
    translated = 0
    failed = 0
    warning: str | None = None

    # 1. Pending / new items: run rule precheck + batched Gemini classify/translate/draft
    ai_queue: list[dict[str, Any]] = []
    rule_forced: dict[int, dict[str, Any]] = {}
    for row in pending_rows:
        pre = _rule_precheck(
            row,
            auto_template_5star_empty=bool(config.get("auto_template_5star_empty", True)),
        )
        if pre and not pre.get("needs_ai_draft"):
            with transaction() as conn:
                conn.execute(
                    """UPDATE customer_interactions
                          SET zh_translation=?, ai_category=?, ai_confidence=?, ai_reason=?,
                              ai_draft_ru=?, ai_draft_zh=?, updated_at=CURRENT_TIMESTAMP
                        WHERE id=?""",
                    (
                        pre.get("zh_translation"),
                        pre.get("ai_category"),
                        pre.get("ai_confidence"),
                        pre.get("ai_reason"),
                        pre.get("ai_draft_ru"),
                        pre.get("ai_draft_zh"),
                        int(row["id"]),
                    ),
                )
            translated += 1
        else:
            if pre:
                rule_forced[int(row["id"])] = pre
            ai_queue.append(row)

    for offset in range(0, len(ai_queue), 10):
        batch = ai_queue[offset : offset + 10]
        try:
            batch_map = classify_batch_with_gemini(
                batch, api_key=api_key, model=model, proxy_url=proxy_url
            )
            with transaction() as conn:
                for row in batch:
                    iid = int(row["id"])
                    res = batch_map.get(iid)
                    if not res:
                        failed += 1
                        continue
                    if iid in rule_forced:
                        res = {
                            **res,
                            "ai_category": rule_forced[iid]["ai_category"],
                            "ai_confidence": rule_forced[iid]["ai_confidence"],
                            "ai_reason": rule_forced[iid]["ai_reason"],
                        }
                    zh_trans = res.get("zh_translation") or (
                        "（买家未填写文字）" if not _combined_text(row) else None
                    )
                    conn.execute(
                        """UPDATE customer_interactions
                              SET zh_translation=COALESCE(NULLIF(?,''), zh_translation),
                                  ai_category=?, ai_confidence=?, ai_reason=?,
                                  ai_draft_ru=COALESCE(NULLIF(?,''), ai_draft_ru),
                                  ai_draft_zh=COALESCE(NULLIF(?,''), ai_draft_zh),
                                  updated_at=CURRENT_TIMESTAMP
                            WHERE id=?""",
                        (
                            zh_trans or "",
                            res.get("ai_category"),
                            res.get("ai_confidence"),
                            res.get("ai_reason"),
                            res.get("ai_draft_ru") or "",
                            res.get("ai_draft_zh") or "",
                            iid,
                        ),
                    )
                    translated += 1
        except Exception as exc:
            warning = f"部分批次翻译失败：{str(exc)[:200]}"
            failed += len(batch)

    # 2. Already replied items: reuse ai_draft_zh if exact match, otherwise batch translate
    replied_ai_queue: list[dict[str, Any]] = []
    for row in replied_rows:
        need_buyer = not str(row.get("zh_translation") or "").strip() and bool(_combined_text(row))
        reply_text = str(row.get("reply_text") or "").strip()
        need_reply = bool(reply_text) and not str(row.get("reply_zh") or "").strip()
        if (
            need_reply
            and not need_buyer
            and str(row.get("ai_draft_zh") or "").strip()
            and reply_text == str(row.get("ai_draft_ru") or "").strip()
        ):
            with transaction() as conn:
                conn.execute(
                    "UPDATE customer_interactions SET reply_zh=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (str(row["ai_draft_zh"]).strip(), int(row["id"])),
                )
            translated += 1
        elif need_buyer or need_reply:
            replied_ai_queue.append(row)

    for offset in range(0, len(replied_ai_queue), 10):
        batch = replied_ai_queue[offset : offset + 10]
        try:
            batch_map = _translate_replied_batch_to_zh(
                batch, api_key=api_key, model=model, proxy_url=proxy_url
            )
            with transaction() as conn:
                for row in batch:
                    iid = int(row["id"])
                    res = batch_map.get(iid)
                    if not res:
                        failed += 1
                        continue
                    conn.execute(
                        """UPDATE customer_interactions
                              SET zh_translation=COALESCE(NULLIF(?,''), zh_translation),
                                  reply_zh=COALESCE(NULLIF(?,''), reply_zh),
                                  updated_at=CURRENT_TIMESTAMP
                            WHERE id=?""",
                        (res.get("zh_translation") or "", res.get("reply_zh") or "", iid),
                    )
                    translated += 1
        except Exception as exc:
            warning = f"部分已回复记录翻译失败：{str(exc)[:200]}"
            failed += len(batch)

    with connect() as conn:
        remaining = int(
            conn.execute(
                """SELECT COUNT(*) AS c FROM customer_interactions
                    WHERE (status IN ('new','pending_review','failed')
                           AND (COALESCE(TRIM(zh_translation),'')=''
                                OR (COALESCE(TRIM(ai_draft_ru),'')<>'' AND COALESCE(TRIM(ai_draft_zh),'')='')))
                       OR (status IN ('auto_replied','manual_replied')
                           AND (COALESCE(TRIM(zh_translation),'')=''
                                OR (COALESCE(TRIM(reply_text),'')<>'' AND COALESCE(TRIM(reply_zh),'')='')))"""
            ).fetchone()["c"]
        )
    return {
        "translated": translated,
        "failed": failed,
        "remaining": remaining,
        "warning": warning,
    }


def _fetch_wb_interactions(account: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    script = ERP_ROOT / "scripts" / "WbFeedbacks.ps1"
    command = [
        POWERSHELL,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-Action",
        "Fetch",
    ]
    credential = resolve_credential_path(account.get("credential_ref"))
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    data = _run(command, timeout=300)
    normalized: list[dict[str, Any]] = []
    for item in data.get("reviews") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        details = item.get("productDetails") or {}
        normalized.append(
            {
                "item_type": "review",
                "external_id": str(item["id"]),
                "platform_sku": str(details.get("supplierArticle") or "").strip() or None,
                "external_product_id": str(details.get("nmId") or "").strip() or None,
                "product_name": str(details.get("productName") or "").strip() or None,
                "author_name": str(item.get("userName") or "").strip() or None,
                "rating": int(item["productValuation"])
                if item.get("productValuation") is not None
                else None,
                "original_text": str(item.get("text") or "").strip(),
                "pros_text": str(item.get("pros") or "").strip() or None,
                "cons_text": str(item.get("cons") or "").strip() or None,
                "created_at_platform": str(item.get("createdDate") or "").strip() or None,
                "raw_json": json.dumps(item, ensure_ascii=False),
            }
        )
    for item in data.get("questions") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        details = item.get("productDetails") or {}
        normalized.append(
            {
                "item_type": "question",
                "external_id": str(item["id"]),
                "platform_sku": str(details.get("supplierArticle") or "").strip() or None,
                "external_product_id": str(details.get("nmId") or "").strip() or None,
                "product_name": str(details.get("productName") or "").strip() or None,
                "author_name": None,
                "rating": None,
                "original_text": str(item.get("text") or "").strip(),
                "pros_text": None,
                "cons_text": None,
                "created_at_platform": str(item.get("createdDate") or "").strip() or None,
                "raw_json": json.dumps(item, ensure_ascii=False),
            }
        )
    return normalized, [str(w) for w in (data.get("warnings") or []) if w]


def _fetch_ozon_interactions(account: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    normalized: list[dict[str, Any]] = []
    warnings: list[str] = []

    # 1. Reviews (may require higher subscription tier)
    try:
        review_data = _ozon_seller_request(
            "/v1/review/list",
            {"limit": 100, "status": "UNPROCESSED", "sort_dir": "DESC"},
            account,
        )
        for item in (review_data or {}).get("reviews") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            normalized.append(
                {
                    "item_type": "review",
                    "external_id": str(item["id"]),
                    "platform_sku": None,
                    "external_product_id": str(item.get("sku") or "").strip() or None,
                    "product_name": None,
                    "author_name": None,
                    "rating": int(item["rating"]) if item.get("rating") is not None else None,
                    "original_text": str(item.get("text") or "").strip(),
                    "pros_text": None,
                    "cons_text": None,
                    "created_at_platform": str(item.get("published_at") or "").strip() or None,
                    "raw_json": json.dumps(item, ensure_ascii=False),
                }
            )
    except Exception as exc:
        msg = str(exc)
        if "subscription" in msg.lower() or "premium" in msg.lower() or "403" in msg:
            warnings.append("Ozon评价接口需更高订阅套餐，已自动跳过评价仅抓取提问")
        else:
            warnings.append(f"Ozon评价抓取失败：{msg[:180]}")

    # 2. Questions
    try:
        q_data = _ozon_seller_request(
            "/v1/question/list",
            {"filter": {"status": "NEW"}, "last_id": ""},
            account,
        )
        for item in (q_data or {}).get("questions") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if int(item.get("answers_count") or 0) > 0:
                continue
            normalized.append(
                {
                    "item_type": "question",
                    "external_id": str(item["id"]),
                    "platform_sku": None,
                    "external_product_id": str(item.get("sku") or "").strip() or None,
                    "product_name": None,
                    "author_name": str(item.get("author_name") or "").strip() or None,
                    "rating": None,
                    "original_text": str(item.get("text") or "").strip(),
                    "pros_text": None,
                    "cons_text": None,
                    "created_at_platform": str(item.get("published_at") or "").strip() or None,
                    "raw_json": json.dumps(item, ensure_ascii=False),
                }
            )
    except Exception as exc:
        msg = str(exc)
        if "subscription" in msg.lower() or "premium" in msg.lower():
            warnings.append("Ozon提问接口需要订阅，已跳过")
        else:
            warnings.append(f"Ozon提问抓取失败：{msg[:180]}")

    return normalized, warnings


def _match_local_sku(
    conn: sqlite3.Connection,
    account_id: int,
    platform_sku: str | None,
    external_product_id: str | None,
) -> sqlite3.Row | None:
    if platform_sku:
        row = conn.execute(
            "SELECT id,platform_sku,name,chinese_name FROM skus WHERE account_id=? AND LOWER(TRIM(platform_sku))=LOWER(TRIM(?)) LIMIT 1",
            (account_id, platform_sku),
        ).fetchone()
        if row:
            return row
    if external_product_id:
        row = conn.execute(
            "SELECT id,platform_sku,name,chinese_name FROM skus WHERE account_id=? AND external_id=? LIMIT 1",
            (account_id, external_product_id),
        ).fetchone()
        if row:
            return row
    return None


def _send_wb_reply(account: dict[str, Any], item_type: str, external_id: str, reply_text: str) -> None:
    script = ERP_ROOT / "scripts" / "WbFeedbacks.ps1"
    action = "ReplyReview" if item_type == "review" else "ReplyQuestion"
    command = [
        POWERSHELL,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-Action",
        action,
        "-ItemId",
        external_id,
    ]
    credential = resolve_credential_path(account.get("credential_ref"))
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    result = subprocess.run(
        command,
        input=reply_text.encode("utf-8"),
        capture_output=True,
        timeout=240,
        env=collector_environment(),
    )
    stdout = _decode_output(result.stdout)
    stderr = _decode_output(result.stderr)
    if result.returncode != 0:
        detail = (stderr or stdout).strip()
        lowered = detail.lower()
        if "read-only token" in lowered:
            raise CollectorError(
                "该店铺的 WB API Token 为只读权限，无法回复评价/提问；请在 WB 后台重新生成不勾选「仅读取」且包含「评价与提问」权限的读写 Token"
            )
        if "http 403" in lowered:
            raise CollectorError(
                "WB 接口拒绝回复（HTTP 403），请确认该店铺 Token 具有「评价与提问」读写权限"
            )
        raise CollectorError(detail[:500] or f"WB 回复失败（退出码 {result.returncode}）")
    _json_from_output(stdout)


def _send_ozon_reply(
    account: dict[str, Any],
    item_type: str,
    external_id: str,
    external_product_id: str | None,
    reply_text: str,
) -> None:
    if item_type == "review":
        _ozon_seller_request(
            "/v1/review/comment/create",
            {
                "review_id": external_id,
                "text": reply_text,
                "mark_review_as_processed": True,
            },
            account,
        )
    else:
        sku_val = int(external_product_id) if str(external_product_id or "").isdigit() else external_product_id
        _ozon_seller_request(
            "/v1/question/answer/create",
            {
                "question_id": external_id,
                "sku": sku_val,
                "text": reply_text,
            },
            account,
        )


def send_platform_reply(
    account: dict[str, Any], interaction: dict[str, Any], reply_text: str
) -> None:
    text = str(reply_text or "").strip()
    if len(text) < 2:
        raise ValueError("回复内容至少需要 2 个字符")
    platform = str(account["platform"]).lower()
    if platform == "wb":
        _send_wb_reply(account, interaction["item_type"], interaction["external_id"], text)
    elif platform == "ozon":
        _send_ozon_reply(
            account,
            interaction["item_type"],
            interaction["external_id"],
            interaction.get("external_product_id"),
            text,
        )
    else:
        raise ValueError(f"暂不支持平台 {platform} 的自动回复")


_UNFINISHED_DRAFT_MARKERS = (
    "уточним информацию",
    "вернемся с ответом",
    "вернёмся с ответом",
    "уточним и ответим",
)


def _has_unfinished_placeholder(text: str) -> bool:
    if re.search(r"\[[^\]\n]{1,40}\]", text):
        return True
    lowered = text.lower()
    return any(marker in lowered for marker in _UNFINISHED_DRAFT_MARKERS)


def _can_auto_reply(
    config: dict[str, Any],
    policy: dict[str, bool],
    item_type: str,
    category: str | None,
    confidence: float | None,
    draft_ru: str | None,
    rating: int | None = None,
) -> bool:
    if config.get("dry_run", True):
        return False
    cleaned_draft = str(draft_ru or "").strip()
    if not cleaned_draft:
        return False
    if _has_unfinished_placeholder(cleaned_draft):
        return False
    if item_type == "review":
        if not policy.get("auto_reply_reviews", False):
            return False
        if rating is not None:
            return int(rating) >= 4
        if category not in {"auto_praise", "auto_general"}:
            return False
        return float(confidence or 0.0) >= float(config.get("min_confidence") or 0.85)
    if item_type == "question":
        if not policy.get("auto_reply_questions", False):
            return False
        if category not in {"auto_praise", "auto_general"}:
            return False
        return float(confidence or 0.0) >= float(config.get("min_confidence") or 0.85)
    return False


def _dispatch_backlog_auto_replies(
    config: dict[str, Any],
    accounts_by_id: dict[int, dict[str, Any]],
    account_ids: list[int] | None,
) -> tuple[int, int, set[int]]:
    """Send ready pending auto-replies (including prior HTTP 429 retries) before fetching.

    Running this BEFORE Fetch ensures strict rate-limited WB stores (e.g. 1 req / 12 min)
    spend their fresh API quota on delivering queued replies rather than burning it on Fetch.
    """
    if config.get("dry_run", True):
        return 0, 0, set()
    with connect() as conn:
        backlog_rows = rows_to_dicts(
            conn.execute(
                """SELECT c.*
                     FROM customer_interactions c
                    WHERE c.status='pending_review'
                      AND (
                          c.ai_category IN ('auto_praise','auto_general')
                          OR (c.item_type='review' AND c.rating >= 4)
                      )
                      AND COALESCE(TRIM(c.ai_draft_ru),'')<>''
                      AND (
                          c.last_error IS NULL
                          OR c.last_error LIKE '%HTTP 429%'
                          OR c.last_error LIKE '%Too Many Requests%'
                      )
                    ORDER BY c.id"""
            ).fetchall()
        )
    sent_count = 0
    failed_count = 0
    replied_accounts: set[int] = set()
    wanted_ids = set(int(i) for i in account_ids) if account_ids else None
    for row in backlog_rows:
        acc_id = int(row["account_id"])
        if wanted_ids is not None and acc_id not in wanted_ids:
            continue
        account = accounts_by_id.get(acc_id)
        if not account or not account.get("enabled"):
            continue
        policy = effective_store_policy(config, acc_id, str(row["platform"]))
        if not _can_auto_reply(
            config,
            policy,
            str(row["item_type"]),
            row.get("ai_category"),
            row.get("ai_confidence"),
            row.get("ai_draft_ru"),
            rating=row.get("rating"),
        ):
            continue
        draft_ru = str(row["ai_draft_ru"]).strip()
        draft_zh = str(row.get("ai_draft_zh") or "").strip() or None
        is_high_star = (
            row.get("item_type") == "review"
            and row.get("rating") is not None
            and int(row["rating"]) >= 4
        )
        is_template = is_high_star and not _combined_text(row)
        next_category = "auto_praise" if is_high_star else row.get("ai_category")
        try:
            send_platform_reply(account, row, draft_ru)
            with transaction() as conn:
                conn.execute(
                    """UPDATE customer_interactions
                          SET ai_category=?, status='auto_replied', reply_text=?, reply_zh=?,
                              replied_at=?, reply_source=?, last_error=NULL,
                              updated_at=CURRENT_TIMESTAMP
                        WHERE id=?""",
                    (
                        next_category,
                        draft_ru,
                        draft_zh,
                        utc_now(),
                        "template" if is_template else "ai_auto",
                        int(row["id"]),
                    ),
                )
            sent_count += 1
            replied_accounts.add(acc_id)
        except Exception as exc:
            with transaction() as conn:
                conn.execute(
                    """UPDATE customer_interactions
                          SET last_error=?, updated_at=CURRENT_TIMESTAMP
                        WHERE id=?""",
                    (f"自动回复发送失败，已转人工：{str(exc)[:280]}", int(row["id"])),
                )
            failed_count += 1
    return sent_count, failed_count, replied_accounts


def sync_customer_interactions(
    account_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Fetch unanswered reviews & questions, classify with rules + Gemini, and auto-reply per store policy."""
    if not _INTERACTION_LOCK.acquire(blocking=False):
        raise RuntimeError("已有评价与提问同步任务正在运行")
    run_id = 0
    try:
        with transaction() as conn:
            run_id = int(
                conn.execute(
                    "INSERT INTO interaction_sync_runs(started_at,status) VALUES(?, 'running')",
                    (utc_now(),),
                ).lastrowid
            )
            config = read_cs_config(conn)
            accounts = rows_to_dicts(
                conn.execute(
                    "SELECT * FROM accounts WHERE enabled=1 AND platform IN ('wb','ozon') ORDER BY id"
                ).fetchall()
            )
        if account_ids:
            wanted_set = set(int(i) for i in account_ids)
            accounts = [a for a in accounts if int(a["id"]) in wanted_set]

        store_reports: list[dict[str, Any]] = []
        total_fetched = 0
        total_auto_replied = 0
        total_failed = 0
        to_classify_ids: list[int] = []

        # Step 0: Prioritize dispatching already-queued auto-replies (including 429 retries)
        # BEFORE calling Fetch, so strict rate-limited stores deliver replies first.
        with connect() as conn:
            all_accounts_by_id = {
                int(a["id"]): a
                for a in rows_to_dicts(conn.execute("SELECT * FROM accounts").fetchall())
            }
        pre_replied, pre_failed, pre_replied_accounts = _dispatch_backlog_auto_replies(
            config, all_accounts_by_id, account_ids
        )
        total_auto_replied += pre_replied
        total_failed += pre_failed

        for account in accounts:
            acc_id = int(account["id"])
            platform = str(account["platform"])
            policy = effective_store_policy(config, acc_id, platform)
            if not policy["fetch_enabled"]:
                store_reports.append(
                    {
                        "account_id": acc_id,
                        "store_name": account["name"],
                        "platform": platform,
                        "status": "skipped",
                        "note": "该店铺已关闭自动抓取",
                    }
                )
                continue
            try:
                if platform == "wb":
                    items, warnings = _fetch_wb_interactions(account)
                else:
                    items, warnings = _fetch_ozon_interactions(account)
                inserted = 0
                with transaction() as conn:
                    for item in items:
                        sku_row = _match_local_sku(
                            conn,
                            acc_id,
                            item.get("platform_sku"),
                            item.get("external_product_id"),
                        )
                        sku_id = int(sku_row["id"]) if sku_row else None
                        p_sku = item.get("platform_sku") or (sku_row["platform_sku"] if sku_row else None)
                        p_name = item.get("product_name") or (sku_row["name"] if sku_row else None)
                        existing = conn.execute(
                            """SELECT id,status FROM customer_interactions
                               WHERE account_id=? AND item_type=? AND external_id=?""",
                            (acc_id, item["item_type"], item["external_id"]),
                        ).fetchone()
                        if existing:
                            if existing["status"] == "new":
                                to_classify_ids.append(int(existing["id"]))
                            continue
                        cursor = conn.execute(
                            """INSERT INTO customer_interactions
                               (account_id,platform,item_type,external_id,sku_id,platform_sku,
                                external_product_id,product_name,author_name,rating,
                                original_text,pros_text,cons_text,created_at_platform,
                                status,raw_json,fetched_at,updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'new',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
                            (
                                acc_id,
                                platform,
                                item["item_type"],
                                item["external_id"],
                                sku_id,
                                p_sku,
                                item.get("external_product_id"),
                                p_name,
                                item.get("author_name"),
                                item.get("rating"),
                                item.get("original_text") or "",
                                item.get("pros_text"),
                                item.get("cons_text"),
                                item.get("created_at_platform"),
                                item.get("raw_json"),
                            ),
                        )
                        to_classify_ids.append(int(cursor.lastrowid))
                        inserted += 1
                total_fetched += inserted
                store_reports.append(
                    {
                        "account_id": acc_id,
                        "store_name": account["name"],
                        "platform": platform,
                        "status": "success",
                        "fetched_total": len(items),
                        "new_items": inserted,
                        "warnings": warnings,
                    }
                )
            except Exception as exc:
                err_msg = str(exc)
                if (
                    acc_id in pre_replied_accounts
                    and ("HTTP 429" in err_msg or "Too Many Requests" in err_msg)
                ):
                    store_reports.append(
                        {
                            "account_id": acc_id,
                            "store_name": account["name"],
                            "platform": platform,
                            "status": "success",
                            "fetched_total": 0,
                            "new_items": 0,
                            "warnings": [
                                "本轮已优先发出待发自动回复并触发平台限频冷却，新消息抓取自动顺延至下次同步"
                            ],
                        }
                    )
                else:
                    total_failed += 1
                    store_reports.append(
                        {
                            "account_id": acc_id,
                            "store_name": account["name"],
                            "platform": platform,
                            "status": "failed",
                            "error": err_msg[:300],
                        }
                    )

        # Also pick up any previously unclassified 'new' items in DB, plus
        # items that fell back due to transient AI failure on active stores so
        # they automatically recover once Gemini/proxy is healthy again.
        with connect() as conn:
            accounts_by_id = {
                int(a["id"]): a
                for a in rows_to_dicts(conn.execute("SELECT * FROM accounts").fetchall())
            }
            active_fetch_ids = {
                int(a["id"])
                for a in accounts
                if effective_store_policy(config, int(a["id"]), str(a["platform"]))["fetch_enabled"]
            }
            candidate_rows = rows_to_dicts(
                conn.execute(
                    """SELECT c.*, s.chinese_name
                         FROM customer_interactions c
                         LEFT JOIN skus s ON s.id=c.sku_id
                        WHERE c.status='new'
                           OR (
                               c.status='pending_review'
                               AND COALESCE(c.ai_confidence, 0)=0
                               AND (
                                   COALESCE(c.ai_reason,'') LIKE 'AI调用失败%'
                                   OR COALESCE(c.ai_reason,'') LIKE '未配置Gemini Key%'
                               )
                           )
                        ORDER BY c.id"""
                ).fetchall()
            )
            new_rows = [
                row
                for row in candidate_rows
                if row["status"] == "new" or int(row["account_id"]) in active_fetch_ids
            ]

        # Step 2: Rule precheck + batched Gemini classification
        ai_queue: list[dict[str, Any]] = []
        rule_forced: dict[int, dict[str, Any]] = {}
        direct_ready: dict[int, dict[str, Any]] = {}
        for row in new_rows:
            pre = _rule_precheck(
                row,
                auto_template_5star_empty=bool(config.get("auto_template_5star_empty", True)),
            )
            if pre and not pre.get("needs_ai_draft"):
                direct_ready[int(row["id"])] = pre
            else:
                if pre:
                    rule_forced[int(row["id"])] = pre
                ai_queue.append(row)

        ai_results: dict[int, dict[str, Any]] = {}
        ai_warning: str | None = None
        if ai_queue:
            api_key = load_gemini_api_key()
            if not api_key:
                ai_warning = "未配置 Gemini API Key，新抓取的评价/提问已全部转入待定队列"
                for row in ai_queue:
                    ai_results[int(row["id"])] = _heuristic_fallback(row, "未配置Gemini Key")
            else:
                model = str(config.get("model") or "gemini-2.5-flash")
                proxy_url = str(config.get("proxy_url") or "")
                for offset in range(0, len(ai_queue), 10):
                    batch = ai_queue[offset : offset + 10]
                    try:
                        batch_map = classify_batch_with_gemini(
                            batch,
                            api_key=api_key,
                            model=model,
                            proxy_url=proxy_url,
                        )
                        ai_results.update(batch_map)
                    except Exception as exc:
                        ai_warning = f"Gemini 分类异常，已安全转入待定：{str(exc)[:200]}"
                        for row in batch:
                            ai_results[int(row["id"])] = _heuristic_fallback(row, "AI调用失败")

        # Step 3: Persist classifications & execute allowed auto-replies per store policy
        pending_added = 0
        attempted_in_step3: set[int] = set()
        for row in new_rows:
            iid = int(row["id"])
            attempted_in_step3.add(iid)
            res = direct_ready.get(iid) or ai_results.get(iid) or _heuristic_fallback(row, "未返回分类")
            # Hard rule always overrides AI category so 1-3 star or risk keywords NEVER auto-reply
            if iid in rule_forced:
                res = {
                    **res,
                    "ai_category": rule_forced[iid]["ai_category"],
                    "ai_confidence": rule_forced[iid]["ai_confidence"],
                    "ai_reason": rule_forced[iid]["ai_reason"],
                }

            # Normalize 4-5 star reviews with a valid draft to auto_praise per rule
            if (
                str(row["item_type"]) == "review"
                and row.get("rating") is not None
                and int(row["rating"]) >= 4
                and str(res.get("ai_draft_ru") or "").strip()
                and res.get("ai_category") != "auto_praise"
            ):
                base_reason = str(res.get("ai_reason") or "").strip()
                res = {
                    **res,
                    "ai_category": "auto_praise",
                    "ai_reason": f"{base_reason}（4-5星按规则自动回复）" if base_reason else "4-5星评价按规则自动回复",
                }

            account = accounts_by_id.get(int(row["account_id"]))
            policy = effective_store_policy(
                config, int(row["account_id"]), str(row["platform"])
            )
            should_auto = account is not None and _can_auto_reply(
                config,
                policy,
                str(row["item_type"]),
                res.get("ai_category"),
                res.get("ai_confidence"),
                res.get("ai_draft_ru"),
                rating=row.get("rating"),
            )

            final_status = "pending_review"
            reply_text = None
            reply_zh = None
            replied_at = None
            reply_source = None
            last_error = None

            if should_auto:
                try:
                    send_platform_reply(account, row, str(res["ai_draft_ru"]))
                    final_status = "auto_replied"
                    reply_text = str(res["ai_draft_ru"]).strip()
                    reply_zh = str(res.get("ai_draft_zh") or "").strip() or None
                    replied_at = utc_now()
                    reply_source = "template" if iid in direct_ready else "ai_auto"
                    total_auto_replied += 1
                except Exception as exc:
                    final_status = "pending_review"
                    last_error = f"自动回复发送失败，已转人工：{str(exc)[:280]}"
                    total_failed += 1
                    pending_added += 1
            else:
                pending_added += 1

            with transaction() as conn:
                conn.execute(
                    """UPDATE customer_interactions
                          SET zh_translation=?, ai_category=?, ai_confidence=?, ai_reason=?,
                              ai_draft_ru=?, ai_draft_zh=?, status=?, reply_text=?, reply_zh=?,
                              replied_at=?, reply_source=?, last_error=?, updated_at=CURRENT_TIMESTAMP
                        WHERE id=?""",
                    (
                        res.get("zh_translation") or None,
                        res.get("ai_category"),
                        res.get("ai_confidence"),
                        res.get("ai_reason"),
                        res.get("ai_draft_ru") or None,
                        res.get("ai_draft_zh") or None,
                        final_status,
                        reply_text,
                        reply_zh,
                        replied_at,
                        reply_source,
                        last_error,
                        iid,
                    ),
                )

        # Step 4 was moved to Step 0 (_dispatch_backlog_auto_replies) so queued replies
        # are always delivered before Fetch consumes strict store rate limits.
        _ = attempted_in_step3

        with transaction() as conn:
            pending_total = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM customer_interactions WHERE status='pending_review'"
                ).fetchone()["c"]
            )
            run_status = "success" if total_failed == 0 else ("partial" if any(s["status"] == "success" for s in store_reports) else "failed")
            details = {
                "dry_run": bool(config.get("dry_run", True)),
                "ai_warning": ai_warning,
                "stores": store_reports,
            }
            conn.execute(
                """UPDATE interaction_sync_runs
                      SET finished_at=?, status=?, fetched=?, auto_replied=?,
                          pending_count=?, failed=?, details_json=?
                    WHERE id=?""",
                (
                    utc_now(),
                    run_status,
                    total_fetched,
                    total_auto_replied,
                    pending_total,
                    total_failed,
                    json.dumps(details, ensure_ascii=False),
                    run_id,
                ),
            )
            config["last_sync_at"] = utc_now()
            config["last_sync_status"] = run_status
            config["last_sync_warning"] = ai_warning
            conn.execute(
                """INSERT INTO settings(key,value_json,updated_at)
                   VALUES('customer_service',?,CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                                                  updated_at=CURRENT_TIMESTAMP""",
                (json.dumps(config, ensure_ascii=False),),
            )
        return {
            "run_id": run_id,
            "status": run_status,
            "fetched": total_fetched,
            "auto_replied": total_auto_replied,
            "pending_added": pending_added,
            "pending_total": pending_total,
            "failed": total_failed,
            "ai_warning": ai_warning,
            "stores": store_reports,
        }
    except Exception as exc:
        if run_id:
            with transaction() as conn:
                conn.execute(
                    """UPDATE interaction_sync_runs
                          SET finished_at=?, status='failed', failed=1, details_json=?
                        WHERE id=?""",
                    (utc_now(), json.dumps({"error": str(exc)}, ensure_ascii=False), run_id),
                )
        raise
    finally:
        _INTERACTION_LOCK.release()


def start_background_interaction_sync(account_ids: list[int] | None = None) -> threading.Thread:
    thread = threading.Thread(
        target=sync_customer_interactions,
        args=(account_ids,),
        name="erp-interactions-sync",
        daemon=True,
    )
    thread.start()
    return thread


def manual_reply_interaction(
    interaction_id: int, reply_text: str, *, reply_zh: str | None = None
) -> dict[str, Any]:
    text = str(reply_text or "").strip()
    if len(text) < 2:
        raise ValueError("回复内容至少需要 2 个字符")
    with connect() as conn:
        config = read_cs_config(conn)
        row = conn.execute(
            "SELECT * FROM customer_interactions WHERE id=?", (interaction_id,)
        ).fetchone()
        if not row:
            raise ValueError("评价或提问记录不存在")
        account = conn.execute(
            "SELECT * FROM accounts WHERE id=?", (row["account_id"],)
        ).fetchone()
        if not account:
            raise ValueError("关联店铺不存在")
    send_platform_reply(dict(account), dict(row), text)
    resolved_zh = str(reply_zh or "").strip()
    if not resolved_zh and str(row["ai_draft_zh"] or "").strip() and text == str(row["ai_draft_ru"] or "").strip():
        resolved_zh = str(row["ai_draft_zh"]).strip()
    if not resolved_zh:
        api_key = load_gemini_api_key()
        if api_key:
            try:
                resolved_zh = _translate_reply_text_to_zh(
                    text,
                    api_key=api_key,
                    model=str(config.get("model") or "gemini-2.5-flash"),
                    proxy_url=str(config.get("proxy_url") or ""),
                )
            except Exception:
                resolved_zh = ""
    now_str = utc_now()
    with transaction() as conn:
        conn.execute(
            """UPDATE customer_interactions
                  SET status='manual_replied', reply_text=?, reply_zh=?, replied_at=?,
                      reply_source='manual', last_error=NULL, updated_at=CURRENT_TIMESTAMP
                WHERE id=?""",
            (text, resolved_zh or None, now_str, interaction_id),
        )
    return {
        "id": interaction_id,
        "status": "manual_replied",
        "replied_at": now_str,
        "reply_zh": resolved_zh,
    }


def ignore_interaction(interaction_id: int) -> dict[str, Any]:
    with transaction() as conn:
        cursor = conn.execute(
            """UPDATE customer_interactions
                  SET status='ignored', updated_at=CURRENT_TIMESTAMP
                WHERE id=?""",
            (interaction_id,),
        )
        if cursor.rowcount == 0:
            raise ValueError("记录不存在")
    return {"id": interaction_id, "status": "ignored"}


def list_interactions(params: dict[str, list[str]]) -> dict[str, Any]:
    status = params.get("status", ["pending_review"])[0].strip()
    account_id = params.get("account_id", [""])[0].strip()
    item_type = params.get("item_type", [""])[0].strip()
    category = params.get("category", [""])[0].strip()
    search = params.get("search", [""])[0].strip()

    sql = """SELECT c.*, a.name AS store_name, s.chinese_name, s.operator
               FROM customer_interactions c
               JOIN accounts a ON a.id=c.account_id
               LEFT JOIN skus s ON s.id=c.sku_id
              WHERE 1=1"""
    args: list[Any] = []
    if status and status != "all":
        sql += " AND c.status=?"
        args.append(status)
    if account_id.isdigit():
        sql += " AND c.account_id=?"
        args.append(int(account_id))
    if item_type in {"review", "question"}:
        sql += " AND c.item_type=?"
        args.append(item_type)
    if category:
        sql += " AND c.ai_category=?"
        args.append(category)
    if search:
        sql += """ AND (c.original_text LIKE ? OR COALESCE(c.zh_translation,'') LIKE ?
                        OR COALESCE(c.reply_text,'') LIKE ? OR COALESCE(c.reply_zh,'') LIKE ?
                        OR COALESCE(c.ai_draft_zh,'') LIKE ?
                        OR COALESCE(c.platform_sku,'') LIKE ? OR COALESCE(s.chinese_name,'') LIKE ?
                        OR COALESCE(c.product_name,'') LIKE ?)"""
        term = f"%{search}%"
        args.extend([term, term, term, term, term, term, term, term])
    sql += " ORDER BY COALESCE(c.created_at_platform, c.fetched_at) DESC, c.id DESC LIMIT 200"

    with connect() as conn:
        items = rows_to_dicts(conn.execute(sql, args).fetchall())
        counts = {
            row["status"]: int(row["cnt"])
            for row in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM customer_interactions GROUP BY status"
            )
        }
        total_count = sum(counts.values())
    for item in items:
        item.pop("raw_json", None)
    return {
        "items": items,
        "counts": {
            "pending_review": counts.get("pending_review", 0),
            "auto_replied": counts.get("auto_replied", 0),
            "manual_replied": counts.get("manual_replied", 0),
            "ignored": counts.get("ignored", 0),
            "failed": counts.get("failed", 0),
            "new": counts.get("new", 0),
            "all": total_count,
        },
    }


def interactions_config_payload() -> dict[str, Any]:
    with connect() as conn:
        config = read_cs_config(conn)
        accounts = rows_to_dicts(
            conn.execute(
                """SELECT id,platform,name,enabled FROM accounts
                    WHERE platform IN ('wb','ozon')
                    ORDER BY CASE platform WHEN 'wb' THEN 1 ELSE 2 END, id"""
            ).fetchall()
        )
        runs = rows_to_dicts(
            conn.execute(
                "SELECT * FROM interaction_sync_runs ORDER BY id DESC LIMIT 10"
            ).fetchall()
        )
    stores = []
    for acc in accounts:
        policy = effective_store_policy(config, int(acc["id"]), str(acc["platform"]))
        stores.append(
            {
                "account_id": int(acc["id"]),
                "platform": acc["platform"],
                "store_name": acc["name"],
                "enabled": bool(acc["enabled"]),
                **policy,
            }
        )
    for run in runs:
        try:
            run["details"] = json.loads(run.pop("details_json") or "{}")
        except json.JSONDecodeError:
            run["details"] = {}
    return {
        "config": config,
        "gemini_configured": has_gemini_api_key(),
        "stores": stores,
        "runs": runs,
    }
