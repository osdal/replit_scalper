import { test } from "node:test";
import assert from "node:assert/strict";
import {
  analyzeManualOrderImage,
  ManualAiError,
  parseManualAiImageDataUrl,
  resolveManualAiProvider,
} from "../src/lib/manualAi.ts";

const DATA_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAFgwJ/lK3P9wAAAABJRU5ErkJggg==";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

test("разбирает PNG data URL и отклоняет не-картинки", () => {
  const img = parseManualAiImageDataUrl(DATA_URL);
  assert.equal(img.mimeType, "image/png");
  assert.ok(img.base64.length > 10);
  assert.throws(
    () => parseManualAiImageDataUrl("data:text/plain;base64,AAAA"),
    (e: unknown) => e instanceof ManualAiError && e.status === 400,
  );
});

test("провайдер по умолчанию и неизвестный провайдер", () => {
  assert.equal(resolveManualAiProvider("gemini"), "gemini");
  assert.equal(resolveManualAiProvider("openrouter"), "openrouter");
  assert.throws(
    () => resolveManualAiProvider("unknown"),
    (e: unknown) => e instanceof ManualAiError && e.status === 400,
  );
});

test("Gemini: отправляет inline_data и промпт, возвращает текст", async () => {
  let calledUrl = "";
  let calledInit: RequestInit | undefined;
  const fetchMock = (async (url: string | URL | Request, init?: RequestInit) => {
    calledUrl = String(url);
    calledInit = init;
    return jsonResponse({
      candidates: [{ content: { parts: [{ text: "{\"direction\":\"LONG\"}" }] }, finishReason: "STOP" }],
    });
  }) as typeof fetch;

  const res = await analyzeManualOrderImage(
    {
      prompt: "разбери график",
      imageDataUrl: DATA_URL,
      provider: "gemini",
      apiKey: "test-gemini-key",
      model: "gemini-test-model",
    },
    fetchMock,
  );
  assert.equal(res.provider, "gemini");
  assert.equal(res.model, "gemini-test-model");
  assert.equal(res.text, "{\"direction\":\"LONG\"}");
  assert.match(calledUrl, /models\/gemini-test-model:generateContent$/);
  assert.ok(!calledUrl.includes("test-gemini-key"));
  const headers = calledInit?.headers as Record<string, string>;
  assert.equal(headers["x-goog-api-key"], "test-gemini-key");
  const body = JSON.parse(String(calledInit?.body));
  assert.equal(body.contents[0].parts[0].text, "разбери график");
  assert.equal(body.contents[0].parts[1].inline_data.mime_type, "image/png");
  assert.equal(body.contents[0].parts[1].inline_data.data.includes("base64,"), false);
});

test("OpenRouter: OpenAI-совместимый vision-запрос с image_url", async () => {
  let calledUrl = "";
  let calledInit: RequestInit | undefined;
  const fetchMock = (async (url: string | URL | Request, init?: RequestInit) => {
    calledUrl = String(url);
    calledInit = init;
    return jsonResponse({
      choices: [{ message: { content: "{\"direction\":\"WAIT\"}" }, finish_reason: "stop" }],
    });
  }) as typeof fetch;

  const res = await analyzeManualOrderImage(
    {
      prompt: "prompt text",
      imageDataUrl: DATA_URL,
      provider: "openrouter",
      apiKey: "test-openrouter-key",
      model: "vendor/model:free",
    },
    fetchMock,
  );
  assert.match(calledUrl, /openrouter\.ai\/api\/v1\/chat\/completions$/);
  assert.equal(res.text, "{\"direction\":\"WAIT\"}");
  const headers = calledInit?.headers as Record<string, string>;
  assert.equal(headers.Authorization, "Bearer test-openrouter-key");
  const body = JSON.parse(String(calledInit?.body));
  assert.equal(body.model, "vendor/model:free");
  const content = body.messages[0].content;
  assert.equal(content[0].text, "prompt text");
  assert.equal(content[1].image_url.url, DATA_URL);
});

test("Groq: 429 превращается в понятную ошибку про лимит", async () => {
  const fetchMock = (async () => jsonResponse({ error: { message: "rate limit exceeded" } }, 429)) as typeof fetch;
  await assert.rejects(
    () => analyzeManualOrderImage(
      {
        prompt: "prompt",
        imageDataUrl: DATA_URL,
        provider: "groq",
        apiKey: "test-groq-key",
        model: "vision-model",
      },
      fetchMock,
    ),
    (e: unknown) => e instanceof ManualAiError && e.status === 429 && /лимит/i.test(e.message),
  );
});

test("без ключа возвращает понятную ошибку 400", async () => {
  const oldGemini = process.env.GEMINI_API_KEY;
  const oldGoogle = process.env.GOOGLE_API_KEY;
  delete process.env.GEMINI_API_KEY;
  delete process.env.GOOGLE_API_KEY;
  try {
    await assert.rejects(
      () => analyzeManualOrderImage({
        prompt: "prompt",
        imageDataUrl: DATA_URL,
        provider: "gemini",
        model: "gemini-test-model",
      }),
      (e: unknown) => e instanceof ManualAiError && e.status === 400 && /API-ключ/.test(e.message),
    );
  } finally {
    if (oldGemini === undefined) delete process.env.GEMINI_API_KEY;
    else process.env.GEMINI_API_KEY = oldGemini;
    if (oldGoogle === undefined) delete process.env.GOOGLE_API_KEY;
    else process.env.GOOGLE_API_KEY = oldGoogle;
  }
});
