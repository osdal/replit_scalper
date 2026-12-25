import { logger } from "./logger";

/**
 * Бесплатный автоматический AI-разбор графика для диалога ручного входа.
 *
 * Сервер получает от дашборда уже готовый PNG (data URL) и тот же промпт,
 * который используется для ручного сценария Claude web, и пересылает их
 * одному из бесплатных vision-провайдеров (Gemini / OpenRouter / Groq).
 * Ручной сценарий при этом не меняется: эндпоинт только возвращает текст
 * ответа модели, а дашборд сам разбирает JSON и подставляет поля формы.
 * Ордер автоматически не отправляется.
 */
export type ManualAiProvider = "gemini" | "openrouter" | "groq";

export interface ManualAiInput {
  prompt: string;
  imageDataUrl: string;
  provider?: string;
  apiKey?: string;
  model?: string;
}

export interface ManualAiResult {
  provider: ManualAiProvider;
  model: string;
  text: string;
}

export class ManualAiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ManualAiError";
    this.status = status;
  }
}

export const MANUAL_AI_PROVIDERS: ManualAiProvider[] = ["gemini", "openrouter", "groq"];
export const MANUAL_AI_MAX_PROMPT_CHARS = 30000;
export const MANUAL_AI_MAX_IMAGE_CHARS = 10 * 1024 * 1024;
export const MANUAL_AI_TIMEOUT_MS = 75000;

const GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models";
const OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions";
const GROQ_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions";

export function manualAiDefaultModel(provider: ManualAiProvider): string {
  if (provider === "gemini") {
    return (process.env.MANUAL_AI_GEMINI_MODEL || "gemini-flash-lite-latest").trim();
  }
  if (provider === "openrouter") {
    return (process.env.MANUAL_AI_OPENROUTER_MODEL || "google/gemma-3-27b-it:free").trim();
  }
  return (process.env.MANUAL_AI_GROQ_MODEL || "meta-llama/llama-4-scout-17b-16e-instruct").trim();
}

function manualAiEnvKey(provider: ManualAiProvider): string {
  if (provider === "gemini") {
    return (process.env.GEMINI_API_KEY || process.env.GOOGLE_API_KEY || "").trim();
  }
  if (provider === "openrouter") {
    return (process.env.OPENROUTER_API_KEY || "").trim();
  }
  return (process.env.GROQ_API_KEY || "").trim();
}

function isManualAiProvider(v: string): v is ManualAiProvider {
  return (MANUAL_AI_PROVIDERS as string[]).includes(v);
}

/**
 * Провайдер из запроса, либо первый, для которого на сервере задан ключ
 * (gemini → openrouter → groq). Если ключей нет, возвращаем gemini, чтобы
 * ошибка была понятной и предлагала ввести ключ в UI.
 */
export function resolveManualAiProvider(requested?: string): ManualAiProvider {
  const raw = String(requested ?? "").trim().toLowerCase();
  if (raw) {
    if (!isManualAiProvider(raw)) {
      throw new ManualAiError(
        400,
        `Неизвестный провайдер "${raw}". Доступны: ${MANUAL_AI_PROVIDERS.join(", ")}.`,
      );
    }
    return raw;
  }
  for (const p of MANUAL_AI_PROVIDERS) {
    if (manualAiEnvKey(p)) return p;
  }
  return "gemini";
}

export function parseManualAiImageDataUrl(
  raw: string,
): { mimeType: string; base64: string; dataUrl: string } {
  const value = String(raw ?? "").trim();
  if (!value) {
    throw new ManualAiError(400, "image_data_url обязателен (PNG-скриншот графика в data URL).");
  }
  if (value.length > MANUAL_AI_MAX_IMAGE_CHARS) {
    throw new ManualAiError(413, "Скриншот слишком большой для AI-разбора (лимит ~10 МБ).");
  }
  const m = /^data:(image\/(?:png|jpeg|jpg|webp));base64,([A-Za-z0-9+/=\r\n]+)$/i.exec(value);
  if (!m) {
    throw new ManualAiError(
      400,
      "image_data_url должен быть data URL вида data:image/png;base64,... (PNG/JPEG/WEBP).",
    );
  }
  const mimeType = m[1].toLowerCase() === "image/jpg" ? "image/jpeg" : m[1].toLowerCase();
  const base64 = m[2].replace(/\s+/g, "");
  if (!base64 || base64.length < 16) {
    throw new ManualAiError(400, "Пустые данные изображения в image_data_url.");
  }
  try {
    const buf = Buffer.from(base64, "base64");
    if (!buf.length) throw new Error("empty");
  } catch {
    throw new ManualAiError(400, "Некорректный base64 в image_data_url.");
  }
  return { mimeType, base64, dataUrl: `data:${mimeType};base64,${base64}` };
}

function providerErrorMessage(data: unknown, fallback: string): string {
  if (typeof data === "string") return data.slice(0, 800) || fallback;
  if (!data || typeof data !== "object") return fallback;
  const obj = data as Record<string, any>;
  const err = obj.error;
  if (typeof err === "string") return err.slice(0, 800);
  if (err && typeof err === "object") {
    const msg = err.message ?? err.detail ?? err.code;
    if (typeof msg === "string" && msg.trim()) return msg.trim().slice(0, 800);
  }
  if (typeof obj.message === "string" && obj.message.trim()) return obj.message.trim().slice(0, 800);
  if (typeof obj.detail === "string" && obj.detail.trim()) return obj.detail.trim().slice(0, 800);
  return fallback;
}

function friendlyProviderHttpError(
  provider: ManualAiProvider,
  status: number,
  detail: string,
): ManualAiError {
  const providerName = provider === "gemini"
    ? "Gemini"
    : provider === "openrouter"
      ? "OpenRouter"
      : "Groq";
  if (status === 429) {
    return new ManualAiError(
      429,
      `${providerName}: превышен лимит бесплатного тарифа (429). Повторите позже или выберите другого провайдера. ${detail}`.trim(),
    );
  }
  if (status === 401 || status === 403) {
    return new ManualAiError(
      401,
      `${providerName}: ключ API не принят (${status}). Проверьте ключ в настройках AI-разбора. ${detail}`.trim(),
    );
  }
  if (status === 404) {
    return new ManualAiError(
      400,
      `${providerName}: модель не найдена (404). Проверьте название модели. ${detail}`.trim(),
    );
  }
  return new ManualAiError(
    502,
    `${providerName}: ошибка API (${status}). ${detail}`.trim(),
  );
}

async function providerFetchJson(
  provider: ManualAiProvider,
  url: string,
  init: RequestInit,
  fetchImpl: typeof fetch,
): Promise<unknown> {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), MANUAL_AI_TIMEOUT_MS);
  let resp: Response;
  try {
    resp = await fetchImpl(url, { ...init, signal: ctrl.signal });
  } catch (e: any) {
    if (e?.name === "AbortError" || ctrl.signal.aborted) {
      throw new ManualAiError(
        504,
        `${provider}: провайдер не ответил за ${Math.round(MANUAL_AI_TIMEOUT_MS / 1000)} с. Повторите попытку.`,
      );
    }
    throw new ManualAiError(
      502,
      `${provider}: не удалось связаться с провайдером (${e?.message || "network error"}).`,
    );
  } finally {
    clearTimeout(timer);
  }

  const rawText = await resp.text().catch(() => "");
  let data: unknown = rawText;
  if (rawText) {
    try {
      data = JSON.parse(rawText);
    } catch {
      data = rawText;
    }
  }
  if (!resp.ok) {
    const detail = providerErrorMessage(data, resp.statusText || "request failed");
    // Не логируем тело запроса/ключи, только статус и провайдера.
    logger.warn({ provider, status: resp.status }, "[manual-ai] provider request failed");
    throw friendlyProviderHttpError(provider, resp.status, detail);
  }
  return data;
}

function extractGeminiText(data: unknown): string {
  const obj = (data ?? {}) as Record<string, any>;
  const blockReason = obj.promptFeedback?.blockReason;
  if (blockReason) {
    throw new ManualAiError(422, `Gemini отклонил запрос (blockReason: ${blockReason}).`);
  }
  const candidate = Array.isArray(obj.candidates) ? obj.candidates[0] : null;
  const parts = candidate?.content?.parts;
  if (Array.isArray(parts)) {
    const text = parts
      .map((p: any) => (typeof p?.text === "string" ? p.text : ""))
      .join("")
      .trim();
    if (text) return text;
  }
  const finishReason = candidate?.finishReason;
  if (finishReason && finishReason !== "STOP") {
    throw new ManualAiError(
      422,
      `Gemini не вернул текст (finishReason: ${finishReason}). Попробуйте другую модель или повторите запрос.`,
    );
  }
  throw new ManualAiError(502, "Gemini вернул пустой ответ.");
}

function extractOpenAiText(data: unknown, provider: ManualAiProvider): string {
  const obj = (data ?? {}) as Record<string, any>;
  const content = obj.choices?.[0]?.message?.content;
  let text = "";
  if (typeof content === "string") {
    text = content.trim();
  } else if (Array.isArray(content)) {
    text = content
      .map((part: any) => {
        if (typeof part === "string") return part;
        if (typeof part?.text === "string") return part.text;
        if (typeof part?.content === "string") return part.content;
        return "";
      })
      .join("")
      .trim();
  }
  if (!text) {
    const finishReason = obj.choices?.[0]?.finish_reason;
    throw new ManualAiError(
      502,
      `${provider} вернул пустой ответ${finishReason ? ` (finish_reason: ${finishReason})` : ""}.`,
    );
  }
  return text;
}

async function callGemini(
  model: string,
  apiKey: string,
  prompt: string,
  image: { mimeType: string; base64: string },
  fetchImpl: typeof fetch,
): Promise<string> {
  const url = `${GEMINI_ENDPOINT}/${encodeURIComponent(model)}:generateContent`;
  const data = await providerFetchJson(
    "gemini",
    url,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        // Ключ передаём заголовком, а не в URL, чтобы он не попадал в логи.
        "x-goog-api-key": apiKey,
      },
      body: JSON.stringify({
        contents: [
          {
            role: "user",
            parts: [
              { text: prompt },
              { inline_data: { mime_type: image.mimeType, data: image.base64 } },
            ],
          },
        ],
        generationConfig: {
          temperature: 0.2,
          responseMimeType: "application/json",
        },
      }),
    },
    fetchImpl,
  );
  return extractGeminiText(data);
}

async function callOpenAiCompatible(
  provider: "openrouter" | "groq",
  endpoint: string,
  model: string,
  apiKey: string,
  prompt: string,
  imageDataUrl: string,
  fetchImpl: typeof fetch,
): Promise<string> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${apiKey}`,
  };
  if (provider === "openrouter") {
    // OpenRouter рекомендует указывать источник запроса.
    headers["HTTP-Referer"] = "https://trading-bot.local";
    headers["X-Title"] = "Trading Bot Manual AI";
  }
  const data = await providerFetchJson(
    provider,
    endpoint,
    {
      method: "POST",
      headers,
      body: JSON.stringify({
        model,
        temperature: 0.2,
        messages: [
          {
            role: "user",
            content: [
              { type: "text", text: prompt },
              { type: "image_url", image_url: { url: imageDataUrl } },
            ],
          },
        ],
      }),
    },
    fetchImpl,
  );
  return extractOpenAiText(data, provider);
}

/**
 * Отправляет промпт + изображение выбранному бесплатному vision-провайдеру.
 * Ключ берётся из запроса (введённый пользователем в браузере) либо из env:
 * GEMINI_API_KEY / GOOGLE_API_KEY, OPENROUTER_API_KEY, GROQ_API_KEY.
 */
export async function analyzeManualOrderImage(
  input: ManualAiInput,
  fetchImpl: typeof fetch = fetch,
): Promise<ManualAiResult> {
  const prompt = String(input.prompt ?? "").trim();
  if (!prompt) {
    throw new ManualAiError(400, "prompt обязателен.");
  }
  if (prompt.length > MANUAL_AI_MAX_PROMPT_CHARS) {
    throw new ManualAiError(413, "prompt слишком длинный.");
  }
  const image = parseManualAiImageDataUrl(input.imageDataUrl);
  const provider = resolveManualAiProvider(input.provider);
  const apiKey = String(input.apiKey ?? "").trim() || manualAiEnvKey(provider);
  if (!apiKey) {
    const envName = provider === "gemini"
      ? "GEMINI_API_KEY"
      : provider === "openrouter"
        ? "OPENROUTER_API_KEY"
        : "GROQ_API_KEY";
    throw new ManualAiError(
      400,
      `Не задан API-ключ для ${provider}. Введите ключ в настройках AI-разбора в дашборде или добавьте ${envName} в .env на сервере.`,
    );
  }
  const model = String(input.model ?? "").trim() || manualAiDefaultModel(provider);
  if (!model || model.length > 200) {
    throw new ManualAiError(400, "Некорректное имя модели.");
  }

  let text: string;
  if (provider === "gemini") {
    text = await callGemini(model, apiKey, prompt, image, fetchImpl);
  } else if (provider === "openrouter") {
    text = await callOpenAiCompatible(
      "openrouter",
      OPENROUTER_ENDPOINT,
      model,
      apiKey,
      prompt,
      image.dataUrl,
      fetchImpl,
    );
  } else {
    text = await callOpenAiCompatible(
      "groq",
      GROQ_ENDPOINT,
      model,
      apiKey,
      prompt,
      image.dataUrl,
      fetchImpl,
    );
  }
  return { provider, model, text };
}
