"""護欄：輸入、輸出與政策旗標。

護欄本身是設定（guardrails 集合），依 type 決定在哪一步生效：
  input_pii     進入模型與紀錄前，遮蔽卡號、身分證字號
  input_block   擋掉試圖改寫系統指示的輸入
  flag          政策旗標，回覆樣板用 g.<key> 取用（例：不承諾核准）
  reco_exclude  推薦排除條件（在 reco.py 套用）
  copy_approved 文案需核准才可送出（在 reco.py 套用）
  freq_cap      同一推薦每段對話只出現一次（在 reco.py 套用）
  output_banned 回覆送出前檢查禁用詞
"""
import re


def _on(cfg, type_):
    return [g for g in cfg.get("guardrails", {}).values() if g.get("type") == type_ and g.get("enabled")]


def flags(cfg):
    return {g["key"]: bool(g.get("enabled")) for g in cfg.get("guardrails", {}).values() if g.get("key")}


def mask_pii(cfg, text):
    hits = []
    for g in _on(cfg, "input_pii"):
        for p in g.get("patterns", []):
            def sub(m, label=p["label"]):
                hits.append(label)
                return f"［{label}已遮蔽］"
            text = re.sub(p["regex"], sub, text)
    return text, hits


def blocked_input(cfg, text):
    low = text.lower()
    for g in _on(cfg, "input_block"):
        for phrase in g.get("phrases", []):
            if phrase.lower() in low:
                return g
    return None


def banned_in(cfg, texts):
    found = []
    for g in _on(cfg, "output_banned"):
        for w in g.get("words", []):
            if any(w in (t or "") for t in texts) and w not in found:
                found.append(w)
    return found
