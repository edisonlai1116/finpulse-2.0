"""模型接入層。

執行流程只認得 Provider 介面，不認得任何廠商。預設用 MockProvider：不呼叫外部服務，
回覆內容由宣告式情境產生，這裡只估算 tokens、延遲與成本，讓監控數字有東西可看。

要接真實模型時：
  1. 在 models 集合把該模型的 provider 改成 openai_compat／azure_openai／vertex／bedrock
  2. 設定對應的環境變數（金鑰不進設定庫）
  3. 模型只負責「潤飾語氣」，事實仍來自工具取得的資料，並通過輸出護欄
"""
import json
import os
import urllib.request


class NotConfigured(Exception):
    pass


class Provider:
    name = "base"

    def __init__(self, model):
        self.model = model

    def polish(self, system, draft, facts):
        """把草稿改寫成更自然的語氣。不得新增 facts 以外的數字或承諾。"""
        raise NotImplementedError


class MockProvider(Provider):
    name = "mock"

    def polish(self, system, draft, facts):
        return draft


class OpenAICompatProvider(Provider):
    """任何 OpenAI 相容端點（含 Azure OpenAI、行內 AI Gateway、多數開源推論服務）。
    需要環境變數 FP_LLM_BASE_URL 與 FP_LLM_API_KEY。未在本 PoC 實測。"""
    name = "openai_compat"

    def polish(self, system, draft, facts):
        base, key = os.environ.get("FP_LLM_BASE_URL"), os.environ.get("FP_LLM_API_KEY")
        if not base or not key:
            raise NotConfigured("未設定 FP_LLM_BASE_URL／FP_LLM_API_KEY")
        body = {"model": self.model.get("deployment") or self.model["id"], "temperature": self.model.get("temperature", 0.2),
                "messages": [{"role": "system", "content": system + "\n只能改寫語氣，不得更動或新增任何數字、日期、費率與承諾。"},
                             {"role": "user", "content": f"事實：{json.dumps(facts, ensure_ascii=False)}\n草稿：{draft}"}]}
        req = urllib.request.Request(base.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "api-key": key})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())["choices"][0]["message"]["content"]


class _Stub(Provider):
    hint = ""

    def polish(self, system, draft, facts):
        raise NotConfigured(self.hint)


class VertexProvider(_Stub):
    name = "vertex"
    hint = "Google Vertex AI 轉接尚未實作：在此呼叫 generateContent，介面同 Provider.polish"


class BedrockProvider(_Stub):
    name = "bedrock"
    hint = "AWS Bedrock 轉接尚未實作：在此呼叫 Converse API，介面同 Provider.polish"


PROVIDERS = {"mock": MockProvider, "openai_compat": OpenAICompatProvider, "azure_openai": OpenAICompatProvider,
             "vertex": VertexProvider, "bedrock": BedrockProvider}


def provider_for(model):
    return PROVIDERS.get(model.get("provider", "mock"), MockProvider)(model)


def estimate(model, chars):
    """估算用量（示意）。接真實模型後改讀回應裡的 usage。"""
    tokens = int(chars * 1.6)
    return {"tokens": tokens, "latency_ms": model.get("latency_ms", 0), "cost": round(tokens / 1000 * model.get("cost_per_1k", 0), 4)}
