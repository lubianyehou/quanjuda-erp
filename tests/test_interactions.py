import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class CustomerInteractionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_per_store_switch_and_spec_risk_routing(self):
        from erp.db import connect, transaction
        from erp.interactions import save_cs_config, sync_customer_interactions

        with transaction() as conn:
            wb2_id = int(
                conn.execute(
                    "INSERT INTO accounts(platform,name,settlement_currency) VALUES('wb','WB二店','CNY')"
                ).lastrowid
            )
            wb1_id = int(
                conn.execute("SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1").fetchone()["id"]
            )

        # Turn off dry_run; enable auto_reply_reviews ONLY for wb1, NOT wb2; keep questions OFF for both
        save_cs_config(
            {
                "dry_run": False,
                "min_confidence": 0.85,
                "store_policies": {
                    str(wb1_id): {
                        "fetch_enabled": True,
                        "auto_reply_reviews": True,
                        "auto_reply_questions": False,
                    },
                    str(wb2_id): {
                        "fetch_enabled": True,
                        "auto_reply_reviews": False,
                        "auto_reply_questions": False,
                    },
                },
            }
        )

        def fake_wb_fetch(account):
            if int(account["id"]) == wb1_id:
                return (
                    [
                        {
                            "item_type": "review",
                            "external_id": "rev-5star-empty",
                            "platform_sku": "SKU-A",
                            "external_product_id": "1001",
                            "product_name": "床",
                            "author_name": "Anna",
                            "rating": 5,
                            "original_text": "",
                            "pros_text": None,
                            "cons_text": None,
                            "created_at_platform": "2026-12-07T08:00:00Z",
                            "raw_json": "{}",
                        },
                        {
                            "item_type": "review",
                            "external_id": "rev-4star-empty",
                            "platform_sku": "SKU-A",
                            "external_product_id": "1001",
                            "product_name": "床",
                            "author_name": "Maria",
                            "rating": 4,
                            "original_text": "",
                            "pros_text": None,
                            "cons_text": None,
                            "created_at_platform": "2026-12-07T08:02:00Z",
                            "raw_json": "{}",
                        },
                        {
                            "item_type": "review",
                            "external_id": "rev-praise",
                            "platform_sku": "SKU-A",
                            "external_product_id": "1001",
                            "product_name": "床",
                            "author_name": "Olga",
                            "rating": 5,
                            "original_text": "Отличная кроватка, спасибо!",
                            "pros_text": None,
                            "cons_text": None,
                            "created_at_platform": "2026-12-07T08:05:00Z",
                            "raw_json": "{}",
                        },
                        {
                            "item_type": "review",
                            "external_id": "rev-4star-complaint",
                            "platform_sku": "SKU-A",
                            "external_product_id": "1001",
                            "product_name": "床",
                            "author_name": "Ivan",
                            "rating": 4,
                            "original_text": "Сломалась деталь при сборке, но в целом нормально",
                            "pros_text": None,
                            "cons_text": None,
                            "created_at_platform": "2026-12-07T08:06:00Z",
                            "raw_json": "{}",
                        },
                        {
                            "item_type": "review",
                            "external_id": "rev-3star-risk",
                            "platform_sku": "SKU-A",
                            "external_product_id": "1001",
                            "product_name": "床",
                            "author_name": "Sergey",
                            "rating": 3,
                            "original_text": "Обычная, но дороговато",
                            "pros_text": None,
                            "cons_text": None,
                            "created_at_platform": "2026-12-07T08:07:00Z",
                            "raw_json": "{}",
                        },
                        {
                            "item_type": "question",
                            "external_id": "q-dimensions",
                            "platform_sku": "SKU-A",
                            "external_product_id": "1001",
                            "product_name": "床",
                            "author_name": None,
                            "rating": None,
                            "original_text": "Какой размер спального места и до какого веса?",
                            "pros_text": None,
                            "cons_text": None,
                            "created_at_platform": "2026-12-07T08:10:00Z",
                            "raw_json": "{}",
                        },
                    ],
                    [],
                )
            return (
                [
                    {
                        "item_type": "review",
                        "external_id": "rev-wb2-praise",
                        "platform_sku": "SKU-B",
                        "external_product_id": "2002",
                        "product_name": "床2",
                        "author_name": "Lena",
                        "rating": 5,
                        "original_text": "Супер!",
                        "pros_text": None,
                        "cons_text": None,
                        "created_at_platform": "2026-12-07T08:12:00Z",
                        "raw_json": "{}",
                    }
                ],
                [],
            )

        def fake_gemini(items, **kwargs):
            out = {}
            for item in items:
                ext = item["external_id"]
                if ext == "q-dimensions":
                    out[int(item["id"])] = {
                        "ai_category": "pending_spec",
                        "ai_confidence": 0.96,
                        "zh_translation": "床铺尺寸多大？承重多少？",
                        "ai_reason": "涉及尺寸与承重参数，需人工核实",
                        "ai_draft_ru": "",
                        "ai_draft_zh": "",
                    }
                elif ext == "rev-4star-complaint":
                    # Even if AI classifies a 4-star review as pending_risk with low confidence,
                    # 4-5 star reviews with a draft MUST auto-reply per the new rule!
                    out[int(item["id"])] = {
                        "ai_category": "pending_risk",
                        "ai_confidence": 0.60,
                        "zh_translation": "组装时零件坏了，但总体还可以",
                        "ai_reason": "提及零件损坏",
                        "ai_draft_ru": "Здравствуйте! Спасибо за отзыв и оценку 4 звезды. Нам жаль из-за детали.",
                        "ai_draft_zh": "您好！感谢您的4星评价，很抱歉零件出现问题。",
                    }
                else:
                    # Even if AI mistakenly returns auto_praise on rev-3star-risk,
                    # hard 1-3 star rule MUST override it to pending_risk!
                    out[int(item["id"])] = {
                        "ai_category": "auto_praise",
                        "ai_confidence": 0.95,
                        "zh_translation": "评价测试",
                        "ai_reason": "买家满意",
                        "ai_draft_ru": "Спасибо за отзыв!",
                        "ai_draft_zh": "感谢好评！",
                    }
            return out

        sent_replies = []

        def fake_send(account, interaction, text):
            sent_replies.append((int(account["id"]), interaction["external_id"], text))

        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_wb_fetch), patch(
            "erp.interactions.load_gemini_api_key", return_value="fake-key"
        ), patch("erp.interactions.classify_batch_with_gemini", side_effect=fake_gemini), patch(
            "erp.interactions.send_platform_reply", side_effect=fake_send
        ):
            result = sync_customer_interactions(account_ids=[wb1_id, wb2_id])

        self.assertEqual(result["fetched"], 7)
        # All 4 of wb1's 4-5 star reviews (5-star empty, 4-star empty, 5-star praise, 4-star complaint) auto-replied!
        self.assertEqual(result["auto_replied"], 4)
        sent_ids = {item[1] for item in sent_replies}
        self.assertEqual(
            sent_ids,
            {"rev-5star-empty", "rev-4star-empty", "rev-praise", "rev-4star-complaint"},
        )

        with connect() as conn:
            rows = {
                r["external_id"]: dict(r)
                for r in conn.execute("SELECT * FROM customer_interactions")
            }
        # wb2 had auto_reply_reviews=False -> stays pending_review
        self.assertEqual(rows["rev-wb2-praise"]["status"], "pending_review")
        # 4-star review with complaint still auto-replied and normalized to auto_praise
        self.assertEqual(rows["rev-4star-complaint"]["ai_category"], "auto_praise")
        self.assertEqual(rows["rev-4star-complaint"]["status"], "auto_replied")
        # 4-star empty hit local template
        self.assertEqual(rows["rev-4star-empty"]["reply_source"], "template")
        # 3-star review overrode AI -> pending_risk & pending_review
        self.assertEqual(rows["rev-3star-risk"]["ai_category"], "pending_risk")
        self.assertEqual(rows["rev-3star-risk"]["status"], "pending_review")
        # dimensions question -> pending_spec & pending_review
        self.assertEqual(rows["q-dimensions"]["ai_category"], "pending_spec")
        self.assertEqual(rows["q-dimensions"]["status"], "pending_review")

    def test_dry_run_blocks_all_auto_replies(self):
        from erp.db import connect
        from erp.interactions import save_cs_config, sync_customer_interactions

        with connect() as conn:
            wb1_id = int(
                conn.execute("SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1").fetchone()["id"]
            )

        save_cs_config(
            {
                "dry_run": True,
                "store_policies": {
                    str(wb1_id): {
                        "fetch_enabled": True,
                        "auto_reply_reviews": True,
                        "auto_reply_questions": True,
                    }
                },
            }
        )

        def fake_fetch(_account):
            return (
                [
                    {
                        "item_type": "review",
                        "external_id": "rev-dry",
                        "platform_sku": "SKU-1",
                        "external_product_id": "1001",
                        "product_name": "床",
                        "author_name": "A",
                        "rating": 5,
                        "original_text": "",
                        "pros_text": None,
                        "cons_text": None,
                        "created_at_platform": "2026-12-07T09:00:00Z",
                        "raw_json": "{}",
                    }
                ],
                [],
            )

        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_fetch), patch(
            "erp.interactions.send_platform_reply"
        ) as sender:
            result = sync_customer_interactions(account_ids=[wb1_id])

        self.assertEqual(result["auto_replied"], 0)
        self.assertEqual(sender.call_count, 0)

        # Turning off dry_run dispatches previously queued safe items for enabled stores
        save_cs_config({"dry_run": False})
        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_fetch), patch(
            "erp.interactions.send_platform_reply"
        ) as sender2:
            result2 = sync_customer_interactions(account_ids=[wb1_id])
        self.assertEqual(result2["auto_replied"], 1)
        self.assertEqual(sender2.call_count, 1)

    def test_translate_missing_and_manual_reply_persist_chinese_translations(self):
        from erp.db import connect, transaction
        from erp.interactions import (
            manual_reply_interaction,
            translate_interaction_to_zh,
            translate_missing_interactions,
        )

        with transaction() as conn:
            wb1_id = int(
                conn.execute("SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1").fetchone()["id"]
            )
            cur = conn.execute(
                """INSERT INTO customer_interactions
                   (account_id,platform,item_type,external_id,product_name,original_text,status)
                   VALUES(?, 'wb', 'question', 'q-untranslated', '床', 'Какой размер?', 'pending_review')""",
                (wb1_id,),
            )
            qid = int(cur.lastrowid)

        def fake_classify(batch, **_kwargs):
            return {
                int(row["id"]): {
                    "ai_category": "pending_spec",
                    "ai_confidence": 0.96,
                    "zh_translation": "尺寸是多少？",
                    "ai_reason": "询问产品尺寸，转入待定",
                    "ai_draft_ru": "Здравствуйте! Уточните, пожалуйста, модель.",
                    "ai_draft_zh": "您好！请问您咨询的是哪一款？",
                }
                for row in batch
            }

        with patch("erp.interactions.load_gemini_api_key", return_value="fake-key"), patch(
            "erp.interactions.classify_batch_with_gemini", side_effect=fake_classify
        ):
            batch_res = translate_missing_interactions(limit=20)

        self.assertEqual(batch_res["translated"], 1)
        self.assertEqual(batch_res["remaining"], 0)

        with patch("erp.interactions.load_gemini_api_key", return_value="fake-key"), patch(
            "erp.interactions._gemini_generate_json",
            return_value={"zh_translation": "尺寸是多少？", "reply_zh": "您好，尺寸为 92x55 厘米。"},
        ):
            one_res = translate_interaction_to_zh(
                qid, reply_ru="Здравствуйте, размер 92x55 см."
            )
        self.assertEqual(one_res["reply_zh"], "您好，尺寸为 92x55 厘米。")

        with patch("erp.interactions.send_platform_reply"), patch(
            "erp.interactions.load_gemini_api_key", return_value="fake-key"
        ):
            manual_reply_interaction(
                qid,
                "Здравствуйте, размер 92x55 см.",
                reply_zh="您好，尺寸为 92x55 厘米。",
            )

        with connect() as conn:
            row = conn.execute("SELECT * FROM customer_interactions WHERE id=?", (qid,)).fetchone()
        self.assertEqual(row["zh_translation"], "尺寸是多少？")
        self.assertEqual(row["reply_zh"], "您好，尺寸为 92x55 厘米。")
        self.assertEqual(row["status"], "manual_replied")

    def test_transient_ai_failure_retries_and_auto_replies_on_next_sync(self):
        from erp.db import connect
        from erp.interactions import save_cs_config, sync_customer_interactions

        with connect() as conn:
            wb1_id = int(
                conn.execute("SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1").fetchone()["id"]
            )

        save_cs_config(
            {
                "dry_run": False,
                "store_policies": {
                    str(wb1_id): {
                        "fetch_enabled": True,
                        "auto_reply_reviews": True,
                        "auto_reply_questions": True,
                    }
                },
            }
        )

        review_item = {
            "item_type": "review",
            "external_id": "rev-retry-1",
            "platform_sku": "SKU-1",
            "external_product_id": "1001",
            "product_name": "逗猫棒",
            "author_name": "Buyer",
            "rating": 5,
            "original_text": "Кошка оценила",
            "pros_text": None,
            "cons_text": None,
            "created_at_platform": "2026-12-07T09:36:00Z",
            "raw_json": "{}",
        }

        def fake_fetch(_account):
            return ([review_item], [])

        # Sync 1: Gemini fails transiently -> item safely falls back to pending_review
        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_fetch), patch(
            "erp.interactions.load_gemini_api_key", return_value="fake-key"
        ), patch(
            "erp.interactions.classify_batch_with_gemini",
            side_effect=RuntimeError("Gemini 拒绝当前代理地区"),
        ), patch("erp.interactions.send_platform_reply") as sender1:
            res1 = sync_customer_interactions(account_ids=[wb1_id])
        self.assertEqual(res1["auto_replied"], 0)
        self.assertEqual(sender1.call_count, 0)

        # Sync 2: Gemini recovers -> failed item is retried, classified, and auto-replied
        def fake_classify(batch, **_kwargs):
            return {
                int(row["id"]): {
                    "ai_category": "auto_praise",
                    "ai_confidence": 0.98,
                    "zh_translation": "猫咪很喜欢",
                    "ai_reason": "5星正向好评",
                    "ai_draft_ru": "Здравствуйте! Рады, что кошке понравилось!",
                    "ai_draft_zh": "您好！很高兴猫咪喜欢！",
                }
                for row in batch
            }

        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_fetch), patch(
            "erp.interactions.load_gemini_api_key", return_value="fake-key"
        ), patch(
            "erp.interactions.classify_batch_with_gemini", side_effect=fake_classify
        ), patch("erp.interactions.send_platform_reply") as sender2:
            res2 = sync_customer_interactions(account_ids=[wb1_id])
        self.assertEqual(res2["auto_replied"], 1)
        self.assertEqual(sender2.call_count, 1)

        with connect() as conn:
            row = conn.execute(
                "SELECT status, zh_translation, reply_text, reply_zh FROM customer_interactions WHERE external_id='rev-retry-1'"
            ).fetchone()
        self.assertEqual(row["status"], "auto_replied")
        self.assertEqual(row["zh_translation"], "猫咪很喜欢")
        self.assertEqual(row["reply_zh"], "您好！很高兴猫咪喜欢！")

    def test_transient_429_reply_failure_auto_retries_on_next_sync(self):
        from erp.db import connect
        from erp.interactions import save_cs_config, sync_customer_interactions

        with connect() as conn:
            wb1_id = int(
                conn.execute("SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1").fetchone()["id"]
            )

        save_cs_config(
            {
                "dry_run": False,
                "store_policies": {
                    str(wb1_id): {
                        "fetch_enabled": True,
                        "auto_reply_reviews": True,
                        "auto_reply_questions": False,
                    }
                },
            }
        )

        review_item = {
            "item_type": "review",
            "external_id": "rev-429-retry",
            "platform_sku": "OZON001",
            "external_product_id": "2001",
            "product_name": "婴儿床",
            "author_name": "Buyer",
            "rating": 5,
            "original_text": "Очень удобная кроватка",
            "pros_text": None,
            "cons_text": None,
            "created_at_platform": "2026-12-09T05:36:00Z",
            "raw_json": "{}",
        }

        def fake_fetch(_account):
            return ([review_item], [])

        def fake_classify(batch, **_kwargs):
            return {
                int(row["id"]): {
                    "ai_category": "auto_praise",
                    "ai_confidence": 1.0,
                    "zh_translation": "非常舒适的小床",
                    "ai_reason": "5星好评",
                    "ai_draft_ru": "Здравствуйте! Большое спасибо за отзыв!",
                    "ai_draft_zh": "您好！非常感谢您的评价！",
                }
                for row in batch
            }

        # Sync 1: sending hits WB HTTP 429 -> stays pending_review with 429 error
        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_fetch), patch(
            "erp.interactions.load_gemini_api_key", return_value="fake-key"
        ), patch(
            "erp.interactions.classify_batch_with_gemini", side_effect=fake_classify
        ), patch(
            "erp.interactions.send_platform_reply",
            side_effect=RuntimeError('WB Feedbacks HTTP 429: {"status":429,"title":"Too Many Requests"}'),
        ):
            res1 = sync_customer_interactions(account_ids=[wb1_id])
        self.assertEqual(res1["auto_replied"], 0)
        self.assertEqual(res1["failed"], 1)

        # Sync 2: next sync dispatches the 429-errored item BEFORE fetching,
        # and tolerates a subsequent Fetch 429 on that same rate-limited store!
        call_order = []

        def fake_send2(_account, _interaction, _text):
            call_order.append("send")

        def fake_fetch_429(_account):
            call_order.append("fetch")
            raise RuntimeError("WB Feedbacks HTTP 429: Too Many Requests")

        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_fetch_429), patch(
            "erp.interactions.send_platform_reply", side_effect=fake_send2
        ):
            res2 = sync_customer_interactions(account_ids=[wb1_id])
        self.assertEqual(call_order, ["send", "fetch"])
        self.assertEqual(res2["auto_replied"], 1)
        self.assertEqual(res2["failed"], 0)

        with connect() as conn:
            row = conn.execute(
                "SELECT status, last_error, reply_text FROM customer_interactions WHERE external_id='rev-429-retry'"
            ).fetchone()
        self.assertEqual(row["status"], "auto_replied")
        self.assertIsNone(row["last_error"])
        self.assertIn("Спасибо".lower(), row["reply_text"].lower())

    def test_general_question_auto_replies_while_concrete_spec_and_placeholder_stay_pending(self):
        from erp.db import connect
        from erp.interactions import save_cs_config, sync_customer_interactions

        with connect() as conn:
            wb1_id = int(
                conn.execute("SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1").fetchone()["id"]
            )

        save_cs_config(
            {
                "dry_run": False,
                "min_confidence": 0.85,
                "store_policies": {
                    str(wb1_id): {
                        "fetch_enabled": True,
                        "auto_reply_reviews": True,
                        "auto_reply_questions": True,
                    }
                },
            }
        )

        questions = [
            {
                "item_type": "question",
                "external_id": "q-general-leak",
                "platform_sku": "ru-sun-earphone01",
                "external_product_id": "3001",
                "product_name": "Наушники проводные Type-C, вкладыши, белые",
                "author_name": "Анна",
                "rating": None,
                "original_text": "Здравствуйте, другим не будет слышна музыка?",
                "pros_text": None,
                "cons_text": None,
                "created_at_platform": "2026-12-16T08:00:00Z",
                "raw_json": "{}",
            },
            {
                "item_type": "question",
                "external_id": "q-spec-weight",
                "platform_sku": "SKU-CHAIR",
                "external_product_id": "3002",
                "product_name": "Детский шезлонг-качалка",
                "author_name": "Иван",
                "rating": None,
                "original_text": "На сколько кг рассчитан шезлонг?",
                "pros_text": None,
                "cons_text": None,
                "created_at_platform": "2026-12-16T08:01:00Z",
                "raw_json": "{}",
            },
            {
                "item_type": "question",
                "external_id": "q-unfinished-placeholder",
                "platform_sku": "ru-sun-earphone01",
                "external_product_id": "3001",
                "product_name": "Наушники проводные Type-C",
                "author_name": "Ольга",
                "rating": None,
                "original_text": "А кабель мягкий?",
                "pros_text": None,
                "cons_text": None,
                "created_at_platform": "2026-12-16T08:02:00Z",
                "raw_json": "{}",
            },
        ]

        def fake_fetch(_account):
            return (questions, [])

        def fake_classify(batch, **_kwargs):
            out = {}
            for row in batch:
                ext = row["external_id"]
                if ext == "q-general-leak":
                    out[int(row["id"])] = {
                        "ai_category": "auto_general",
                        "ai_confidence": 0.94,
                        "zh_translation": "您好，别人会听到音乐吗？",
                        "ai_reason": "日常使用体验提问，不涉及具体数值参数",
                        "ai_draft_ru": "Здравствуйте, Анна! При комфортной громкости музыка будет слышна только вам. 😊",
                        "ai_draft_zh": "Анна您好！在正常舒适音量下，音乐只有您自己能听到。😊",
                    }
                elif ext == "q-spec-weight":
                    out[int(row["id"])] = {
                        "ai_category": "pending_spec",
                        "ai_confidence": 0.98,
                        "zh_translation": "摇椅最大承重多少公斤？",
                        "ai_reason": "涉及具体承重公斤数参数，需人工核实",
                        "ai_draft_ru": "Здравствуйте! Уточним информацию и вернёмся с ответом.",
                        "ai_draft_zh": "您好！我们核实信息后回复您。",
                    }
                else:
                    out[int(row["id"])] = {
                        "ai_category": "auto_general",
                        "ai_confidence": 0.95,
                        "zh_translation": "线材软吗？",
                        "ai_reason": "常规体验",
                        "ai_draft_ru": "Здравствуйте! Длина [уточнить] см, очень удобный.",
                        "ai_draft_zh": "您好！长度[待核实]厘米，很方便。",
                    }
            return out

        sent = []
        with patch("erp.interactions._fetch_wb_interactions", side_effect=fake_fetch), patch(
            "erp.interactions.load_gemini_api_key", return_value="fake-key"
        ), patch(
            "erp.interactions.classify_batch_with_gemini", side_effect=fake_classify
        ), patch(
            "erp.interactions.send_platform_reply",
            side_effect=lambda _a, item, text: sent.append((item["external_id"], text)),
        ):
            res = sync_customer_interactions(account_ids=[wb1_id])

        self.assertEqual(res["auto_replied"], 1)
        self.assertEqual([x[0] for x in sent], ["q-general-leak"])
        with connect() as conn:
            rows = {
                r["external_id"]: dict(r)
                for r in conn.execute("SELECT external_id, status, ai_category FROM customer_interactions")
            }
        self.assertEqual(rows["q-general-leak"]["status"], "auto_replied")
        self.assertEqual(rows["q-spec-weight"]["status"], "pending_review")
        self.assertEqual(rows["q-unfinished-placeholder"]["status"], "pending_review")


if __name__ == "__main__":
    unittest.main()
