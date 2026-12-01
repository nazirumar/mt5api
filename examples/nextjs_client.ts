/**
 * Server-side TypeScript client for the Nazbeen MT5 Market Data API.
 *
 * Environment:
 *   MT5_API_BASE_URL          Optional; NEXT_PUBLIC_MT5_API_BASE accepted for
 *                             the non-secret base URL only.
 *   API_KEY / MT5_API_KEY     Required server-side secret for authenticated
 *                             REST calls and first-frame WebSocket auth.
 *
 * Security note: NEXT_PUBLIC_* values are embedded in browser JavaScript and
 * must never contain an API key. Call these helpers from Next.js Route Handlers
 * or Server Components, then expose only the sanitized result to the browser.
 *
 * This client is read-only. It never sends trading commands.
 */

export type Timeframe =
  | "M1" | "M2" | "M3" | "M4" | "M5" | "M6"
  | "M10" | "M12" | "M15" | "M20" | "M30"
  | "H1" | "H2" | "H3" | "H4" | "H6" | "H8" | "H12"
  | "D1" | "W1" | "MN1";

export interface Meta {
  [key: string]: unknown;
}

export interface ApiSuccess<T> {
  success: true;
  data: T;
  meta?: Meta;
}

export interface ApiFailure {
  success: false;
  error: {
    code: string;
    message: string;
    details?: unknown;
  };
  meta?: Meta;
}

export type ApiEnvelope<T> = ApiSuccess<T> | ApiFailure;

export interface Quote {
  symbol: string;
  bid?: number;
  ask?: number;
  last?: number;
  time?: string | number;
  timestamp?: string | number;
  stale?: boolean;
  [key: string]: unknown;
}

export interface Candle {
  time: string | number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number;
  tick_volume?: number;
  real_volume?: number;
  spread?: number;
  completed?: boolean;
  [key: string]: unknown;
}

export interface Health {
  status?: string;
  ok?: boolean;
  mt5_connected?: boolean;
  version?: string;
  time?: string | number;
  [key: string]: unknown;
}

export interface WelcomeMessage {
  type: "welcome";
  data?: unknown;
  [key: string]: unknown;
}

export interface SubscribedMessage {
  type: "subscribed" | "unsubscribed";
  data?: unknown;
  [key: string]: unknown;
}

export interface QuoteMessage {
  type: "quote";
  data: Quote;
  [key: string]: unknown;
}

export interface ConnectionMessage {
  type: "connection";
  data?: { status?: string; [key: string]: unknown };
  [key: string]: unknown;
}

export interface HeartbeatMessage {
  type: "heartbeat" | "pong";
  data?: unknown;
  [key: string]: unknown;
}

export interface ErrorMessage {
  type: "error";
  error?: { code?: string; message?: string; details?: unknown };
  message?: string;
  data?: unknown;
  [key: string]: unknown;
}

export type MarketSocketMessage =
  | WelcomeMessage
  | SubscribedMessage
  | QuoteMessage
  | ConnectionMessage
  | HeartbeatMessage
  | ErrorMessage
  | { type: string; data?: unknown; [key: string]: unknown };

export class MT5ApiError extends Error {
  readonly code: string;
  readonly details?: unknown;
  readonly status?: number;

  constructor(
    message: string,
    code = "UNKNOWN_ERROR",
    details?: unknown,
    status?: number,
  ) {
    super(message);
    this.name = "MT5ApiError";
    this.code = code;
    this.details = details;
    this.status = status;
  }
}

function getBaseUrl(): string {
  return (
    process.env.MT5_API_BASE_URL ||
    process.env.NEXT_PUBLIC_MT5_API_BASE ||
    "http://mt5.nazbeen.test"
  ).replace(/\/+$/, "");
}

function getApiKey(): string | undefined {
  // Server-only secrets. Never read NEXT_PUBLIC_* keys into a browser bundle.
  return process.env.API_KEY || process.env.MT5_API_KEY || undefined;
}

interface RequestOptions {
  params?: Record<string, string | number | boolean | undefined>;
  auth?: boolean;
  method?: "GET" | "POST";
  body?: Record<string, unknown>;
}

async function apiFetch<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { params, auth = true, method = "GET", body } = options;
  const url = new URL(`${getBaseUrl()}${path}`);

  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined) url.searchParams.set(key, String(value));
    }
  }

  const headers = new Headers({ Accept: "application/json" });
  if (body !== undefined) headers.set("Content-Type", "application/json");

  if (auth) {
    const apiKey = getApiKey();
    if (!apiKey) {
      throw new MT5ApiError(
        "API_KEY or MT5_API_KEY is not set in the server environment.",
        "MISSING_API_KEY",
      );
    }
    headers.set("X-API-Key", apiKey);
  }

  let response: Response;
  try {
    response = await fetch(url.toString(), {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    });
  } catch (cause) {
    throw new MT5ApiError(
      `Cannot reach ${getBaseUrl()}. Check that the API and proxy are running.`,
      "CONNECTION_ERROR",
      cause,
    );
  }

  let payload: ApiEnvelope<T>;
  try {
    payload = (await response.json()) as ApiEnvelope<T>;
  } catch (cause) {
    throw new MT5ApiError(
      "API returned invalid JSON.",
      "INVALID_RESPONSE",
      cause,
      response.status,
    );
  }

  if (!payload || typeof payload !== "object") {
    throw new MT5ApiError(
      "API returned an unexpected response shape.",
      "INVALID_RESPONSE",
      payload,
      response.status,
    );
  }

  if (payload.success === false) {
    throw new MT5ApiError(
      payload.error?.message || "API request failed.",
      payload.error?.code || "UNKNOWN_ERROR",
      payload.error?.details,
      response.status,
    );
  }

  if (!response.ok) {
    throw new MT5ApiError(
      `HTTP ${response.status} ${response.statusText}`,
      "HTTP_ERROR",
      undefined,
      response.status,
    );
  }

  return payload.data;
}

/** Public health endpoint; no API key required. */
export async function fetchHealth(): Promise<Health> {
  return apiFetch<Health>("/api/v1/health", { auth: false });
}

/** Batch quotes. Example: ["XAUUSD", "EURUSD"]. */
export async function fetchQuotes(symbols: string[]): Promise<Quote[]> {
  if (!symbols.length) throw new MT5ApiError("At least one symbol is required.", "INVALID_INPUT");
  return apiFetch<Quote[]>("/api/v1/quotes", {
    params: { symbols: symbols.join(",") },
  });
}

/** OHLC candles. Timeframes use MT5 tokens such as M1, M5, H1, MN1. */
export async function fetchCandles(
  symbol: string,
  timeframe: Timeframe = "M1",
  limit = 500,
  start?: string,
  end?: string,
): Promise<Candle[]> {
  return apiFetch<Candle[]>(`/api/v1/candles/${encodeURIComponent(symbol)}`, {
    params: { timeframe, limit, start, end },
  });
}

export interface MarketContextOptions {
  timeframe?: Timeframe | string;
  /** Comma-separated timeframes, e.g. "M1,M5,H1"; overrides `timeframe`. */
  timeframes?: string;
  lookback?: number;
  includeCandles?: boolean;
  includeIndicators?: boolean;
  includeStructure?: boolean;
}

export interface MarketContext {
  symbol: string;
  generated_at: string;
  market_status: string;
  quote: Record<string, unknown>;
  /** Descriptive classifications; never trading signals. */
  context: Record<string, unknown>;
  data_quality: Record<string, unknown>;
  timeframes: Record<string, unknown>;
  session: Record<string, unknown>;
  meta?: Meta;
  [key: string]: unknown;
}

/**
 * Deterministic market-context snapshot derived from real MT5 data.
 *
 * Call this from a server-side Next.js Route Handler that reads a private
 * API_KEY from process.env. Never ship the key in NEXT_PUBLIC_* variables or
 * browser bundles. Use broker-native symbols, including any broker suffix.
 */
export async function fetchMarketContext(
  symbol: string,
  options: MarketContextOptions = {},
): Promise<MarketContext> {
  if (!symbol.trim()) {
    throw new MT5ApiError("A symbol is required.", "INVALID_INPUT");
  }
  return apiFetch<MarketContext>(
    `/api/v1/market/context/${encodeURIComponent(symbol.trim())}`,
    {
      params: {
        timeframe: options.timeframe,
        timeframes: options.timeframes,
        lookback: options.lookback,
        include_candles: options.includeCandles,
        include_indicators: options.includeIndicators,
        include_structure: options.includeStructure,
      },
    },
  );
}

export interface MarketSnapshotOptions {
  /** Comma-separated MT5 timeframes, e.g. "M15,H1,H4,D1". */
  timeframes?: string;
  /** Candles requested per timeframe, bounded by the server. */
  limit?: number;
  includeContext?: boolean;
  includeCandles?: boolean;
  includeIndicators?: boolean;
  includeStructure?: boolean;
}

export interface MarketSnapshot {
  snapshot_id: string;
  symbol: string;
  generated_at: string;
  /** COMPLETE, PARTIAL, or UNAVAILABLE. */
  snapshot_status: string;
  synchronization: Record<string, unknown>;
  quote: Record<string, unknown>;
  timeframes: Record<string, unknown>;
  /** Descriptive agreement counts; never a signal or probability. */
  alignment: Record<string, unknown>;
  session: Record<string, unknown>;
  data_quality: Record<string, unknown>;
  warnings: string[];
  meta?: Meta;
  [key: string]: unknown;
}

/**
 * Bounded multi-timeframe snapshot derived from real MT5 data.
 *
 * Call from a server-side Next.js Route Handler. Return only the fields your
 * UI needs; keep the API key in process.env and out of NEXT_PUBLIC_* variables.
 */
export async function fetchMarketSnapshot(
  symbol: string,
  options: MarketSnapshotOptions = {},
): Promise<MarketSnapshot> {
  if (!symbol.trim()) {
    throw new MT5ApiError("A symbol is required.", "INVALID_INPUT");
  }
  return apiFetch<MarketSnapshot>(
    `/api/v1/market/snapshot/${encodeURIComponent(symbol.trim())}`,
    {
      params: {
        timeframes: options.timeframes,
        limit: options.limit,
        include_context: options.includeContext,
        include_candles: options.includeCandles,
        include_indicators: options.includeIndicators,
        include_structure: options.includeStructure,
      },
    },
  );
}

/* ------------------------------------------------------------------------- *
 * Phase 20 — Data quality and feed reliability
 *
 * These are descriptive measurements of data usability. They are NOT trading
 * signals, win probabilities, predictions, or expected outcomes.
 * ------------------------------------------------------------------------- */

export interface FeedHealth {
  generated_at?: string;
  status: string;
  lifecycle_state: string;
  mt5: Record<string, unknown>;
  collector: Record<string, unknown>;
  feed_activity: Record<string, unknown>;
  recovery: Record<string, unknown>;
  open_issues: Array<Record<string, unknown>>;
  quality: Record<string, unknown>;
  broker_clock?: Record<string, unknown>;
  warnings: string[];
  disclaimer?: string;
  [key: string]: unknown;
}

export interface SymbolQuality {
  generated_at?: string;
  symbol: string;
  timeframe: string;
  lookback: number;
  quote: Record<string, unknown>;
  freshness: Record<string, unknown>;
  validation: Record<string, unknown>;
  candle_integrity: Record<string, unknown>;
  candle_gaps: Record<string, unknown>;
  spread: Record<string, unknown>;
  tracker?: Record<string, unknown>;
  quality: Record<string, unknown>;
  warnings: string[];
  missing_data: string[];
  disclaimer?: string;
  meta?: Meta;
  [key: string]: unknown;
}

export interface ReliabilityEventRecord {
  timestamp?: string;
  level?: string;
  event_id?: string;
  event_type?: string;
  severity?: string;
  symbol?: string;
  timeframe?: string;
  status?: string;
  reason?: string;
  details?: Record<string, unknown>;
  recovery?: Record<string, unknown> | null;
  request_id?: string;
  [key: string]: unknown;
}

export interface SymbolQualityOptions {
  timeframe?: string;
  lookback?: number;
  includeCandleChecks?: boolean;
  includeQuoteChecks?: boolean;
  includeSpreadChecks?: boolean;
}

export interface ReliabilityEventOptions {
  limit?: number;
  symbol?: string;
  severity?: string;
  eventType?: string;
  status?: string;
  start?: string;
  end?: string;
}

/** Global feed reliability status. Call from a server-side route handler. */
export async function fetchFeedHealth(): Promise<FeedHealth> {
  return apiFetch<FeedHealth>("/api/v1/market/feed-health");
}

/** Bounded per-symbol reliability report. Call from a server-side route handler. */
export async function fetchSymbolQuality(
  symbol: string,
  options: SymbolQualityOptions = {},
): Promise<SymbolQuality> {
  if (!symbol.trim()) {
    throw new MT5ApiError("A symbol is required.", "INVALID_INPUT");
  }
  return apiFetch<SymbolQuality>(
    `/api/v1/market/quality/${encodeURIComponent(symbol.trim())}`,
    {
      params: {
        timeframe: options.timeframe,
        lookback: options.lookback,
        include_candle_checks: options.includeCandleChecks,
        include_quote_checks: options.includeQuoteChecks,
        include_spread_checks: options.includeSpreadChecks,
      },
    },
  );
}

/** Deduplicated reliability transitions from existing service events. */
export async function fetchReliabilityEvents(
  options: ReliabilityEventOptions = {},
): Promise<ReliabilityEventRecord[]> {
  return apiFetch<ReliabilityEventRecord[]>("/api/v1/market/reliability/events", {
    params: {
      limit: options.limit,
      symbol: options.symbol,
      severity: options.severity,
      event_type: options.eventType,
      status: options.status,
      start: options.start,
      end: options.end,
    },
  });
}

/* ------------------------------------------------------------------------- *
 * Phase 21 — historical cache, gaps, and bounded repair
 *
 * `coverage_status: COMPLETE` means complete within the cached range only.
 * The broker may have older history that has never been cached. No endpoint
 * fabricates candles; unresolved repair jobs report what the broker returned.
 * ------------------------------------------------------------------------- */

export interface HistoricalCandlePayload {
  result: {
    symbol: string;
    timeframe: string;
    count: number;
    limit: number;
    candles: Candle[];
    source: string;
  };
  metadata: Record<string, unknown>;
}

export interface HistoryCoverage {
  symbol: string;
  timeframe: string;
  cached_candles: number;
  earliest_cached: string;
  latest_cached: string;
  coverage_status: string;
  expected_coverage: string;
  missing_intervals: number;
  [key: string]: unknown;
}

export interface HistoryGap {
  gap_id: number;
  symbol: string;
  timeframe: string;
  gap_start: string;
  gap_end: string;
  severity: string;
  classification: string;
  status: string;
  [key: string]: unknown;
}

export interface RepairJob {
  job_id: string;
  symbol: string;
  timeframe: string;
  start_epoch: number;
  end_epoch: number;
  status: string;
  priority: number;
  fetched_count: number;
  stored_count: number;
  rejected_count: number;
  attempts: number;
  error?: string | null;
  [key: string]: unknown;
}

export interface RepairRequest {
  symbol: string;
  timeframe: string;
  start: string;
  end: string;
}

export interface RepairResult {
  job: RepairJob;
  queued: boolean;
  duplicate: boolean;
}

/** Cache-aware candles with Phase 21 retrieval metadata. */
export async function fetchHistoricalCandles(
  symbol: string,
  options: {
    timeframe?: string;
    limit?: number;
    start?: string;
    end?: string;
  } = {},
): Promise<HistoricalCandlePayload> {
  if (!symbol.trim()) throw new MT5ApiError("A symbol is required.", "INVALID_INPUT");
  return apiFetch<HistoricalCandlePayload>(
    `/api/v1/history/candles/${encodeURIComponent(symbol.trim())}`,
    {
      params: {
        timeframe: options.timeframe,
        limit: options.limit,
        start: options.start,
        end: options.end,
      },
    },
  );
}

/** Per-series coverage of the persistent candle cache. */
export async function fetchHistoryCoverage(options: {
  symbol?: string;
  timeframe?: string;
} = {}): Promise<HistoryCoverage[]> {
  return apiFetch<HistoryCoverage[]>("/api/v1/history/cache/coverage", {
    params: { symbol: options.symbol, timeframe: options.timeframe },
  });
}

/** Bounded cache stats and dry-run maintenance candidates. */
export async function fetchHistoryCacheStats(dryRun = true): Promise<Record<string, unknown>> {
  return apiFetch<Record<string, unknown>>("/api/v1/history/cache/stats", {
    params: { dry_run: dryRun },
  });
}

/** Persisted candle gaps with repair status. */
export async function fetchHistoryGaps(options: {
  symbol?: string;
  timeframe?: string;
  status?: string;
  severity?: string;
  limit?: number;
} = {}): Promise<HistoryGap[]> {
  return apiFetch<HistoryGap[]>("/api/v1/history/gaps", {
    params: {
      symbol: options.symbol,
      timeframe: options.timeframe,
      status: options.status,
      severity: options.severity,
      limit: options.limit,
    },
  });
}

/** Request a bounded MT5-only repair job. Call from a server-side route handler. */
export async function requestHistoryRepair(request: RepairRequest): Promise<RepairResult> {
  if (!request.symbol.trim()) {
    throw new MT5ApiError("A symbol is required.", "INVALID_INPUT");
  }
  return apiFetch<RepairResult>("/api/v1/history/repair", {
    method: "POST",
    body: { ...request, symbol: request.symbol.trim() },
  });
}

/** Sanitized status for one repair job. */
export async function fetchHistoryRepairJob(jobId: string): Promise<RepairJob> {
  return apiFetch<RepairJob>(`/api/v1/history/repair/${encodeURIComponent(jobId)}`);
}

function toWebSocketBase(baseUrl: string): string {
  const url = new URL(baseUrl);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  url.pathname = "";
  url.search = "";
  url.hash = "";
  return url.toString().replace(/\/$/, "");
}

function buildWebSocketUrl(): string {
  // First-message auth keeps the key out of the URL and proxy logs.
  return `${toWebSocketBase(getBaseUrl())}/ws/market`;
}

export interface MarketSocketOptions {
  symbols: string[];
  /** Defaults to server-only API_KEY / MT5_API_KEY if omitted. */
  apiKey?: string;
  /** Optional completed-candle subscriptions. */
  candles?: Array<{ symbol: string; timeframe: string }>;
  /**
   * Opt in to low-frequency reliability events. Default false: quote/candle
   * subscribers do not receive reliability frames unless they ask for them.
   */
  reliability?: boolean;
  onQuote: (quote: Quote, message: QuoteMessage) => void;
  /** Called only when `reliability` is true. Data is descriptive, not a signal. */
  onReliabilityEvent?: (event: ReliabilityEventRecord, message: MarketSocketMessage) => void;
  onStatus: (status: string, message?: MarketSocketMessage) => void;
  onError: (error: Error, message?: MarketSocketMessage) => void;
  pingIntervalMs?: number;
  initialBackoffMs?: number;
  maxBackoffMs?: number;
}

export interface MarketSocketHandle {
  close: () => void;
}

/**
 * Create an auto-reconnecting market WebSocket client.
 *
 * Server message types: auth_required, authenticated, welcome, subscribed,
 * subscribed_candles, unsubscribed, quote, candle, reliability_event,
 * reliability_subscribed, reliability_unsubscribed, connection, heartbeat,
 * pong, error. Payloads arrive inside `data`. Reliability frames require the
 * `reliability: true` option and are never sent to ordinary subscribers.
 */
export function createMarketSocket(options: MarketSocketOptions): MarketSocketHandle {
  const apiKey = options.apiKey || getApiKey();
  if (!apiKey) {
    options.onError(new MT5ApiError("API key is required for the WebSocket.", "MISSING_API_KEY"));
    return { close: () => undefined };
  }
  if (!options.symbols.length) {
    options.onError(new MT5ApiError("At least one symbol is required.", "INVALID_INPUT"));
    return { close: () => undefined };
  }

  const url = buildWebSocketUrl();
  const pingIntervalMs = options.pingIntervalMs ?? 30_000;
  const initialBackoffMs = options.initialBackoffMs ?? 1_000;
  const maxBackoffMs = options.maxBackoffMs ?? 60_000;

  let ws: WebSocket | null = null;
  let closedByClient = false;
  let authenticated = false;
  let subscribed = false;
  let candleSubscribed = false;
  let reliabilitySubscribed = false;
  let reconnectTimer: number | undefined;
  let pingTimer: number | undefined;
  let backoffMs = initialBackoffMs;

  const clearTimers = (): void => {
    if (reconnectTimer !== undefined) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = undefined;
    }
    if (pingTimer !== undefined) {
      window.clearInterval(pingTimer);
      pingTimer = undefined;
    }
  };

  const send = (payload: Record<string, unknown>): boolean => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify(payload));
    return true;
  };

  const subscribe = (): void => {
    if (send({ action: "subscribe", symbols: options.symbols })) {
      subscribed = true;
    }
  };

  const subscribeCandles = (): void => {
    if (options.candles?.length && send({ action: "subscribe_candles", candles: options.candles })) {
      candleSubscribed = true;
    }
  };

  const unsubscribeCandles = (): void => {
    if (candleSubscribed && options.candles?.length) {
      send({ action: "unsubscribe_candles", candles: options.candles });
      candleSubscribed = false;
    }
  };

  const subscribeReliability = (): void => {
    if (options.reliability && send({ action: "subscribe_reliability" })) {
      reliabilitySubscribed = true;
    }
  };

  const unsubscribeReliability = (): void => {
    if (reliabilitySubscribed && send({ action: "unsubscribe_reliability" })) {
      reliabilitySubscribed = false;
    }
  };

  const unsubscribe = (): void => {
    if (subscribed && send({ action: "unsubscribe", symbols: options.symbols })) {
      subscribed = false;
    }
  };

  const handleMessage = (message: MarketSocketMessage): void => {
    switch (message.type) {
      case "auth_required":
        if (!authenticated) {
          authenticated = send({ action: "auth", api_key: apiKey });
          options.onStatus("authenticating", message);
        }
        break;
      case "authenticated":
        authenticated = true;
        options.onStatus("authenticated", message);
        break;
      case "welcome":
        options.onStatus("welcome", message);
        if (!subscribed) subscribe();
        if (!candleSubscribed) subscribeCandles();
        if (!reliabilitySubscribed) subscribeReliability();
        break;
      case "subscribed":
        subscribed = true;
        options.onStatus("subscribed", message);
        break;
      case "subscribed_candles":
        candleSubscribed = true;
        options.onStatus("subscribed_candles", message);
        break;
      case "reliability_subscribed":
        reliabilitySubscribed = Boolean(message.data?.enabled);
        options.onStatus("reliability_subscribed", message);
        break;
      case "reliability_unsubscribed":
        reliabilitySubscribed = false;
        options.onStatus("reliability_unsubscribed", message);
        break;
      case "unsubscribed":
        subscribed = false;
        options.onStatus("unsubscribed", message);
        break;
      case "quote":
        options.onQuote(message.data, message);
        break;
      case "candle":
        options.onStatus("candle", message);
        break;
      case "reliability_event":
        options.onReliabilityEvent?.(message.data as ReliabilityEventRecord, message);
        break;
      case "connection":
        options.onStatus(message.data?.status || "connection", message);
        break;
      case "heartbeat":
      case "pong":
        options.onStatus(message.type, message);
        break;
      case "error": {
        const detail = message.error || { message: message.message };
        options.onError(
          new MT5ApiError(
            String(detail?.message || "WebSocket error"),
            String(detail?.code || "WS_ERROR"),
            detail,
          ),
          message,
        );
        break;
      }
      default:
        options.onStatus(message.type, message);
    }
  };

  const scheduleReconnect = (): void => {
    if (closedByClient || reconnectTimer !== undefined) return;
    options.onStatus("reconnecting");
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = undefined;
      connect();
    }, backoffMs);
    backoffMs = Math.min(backoffMs * 2, maxBackoffMs);
  };

  const connect = (): void => {
    if (closedByClient) return;
    options.onStatus("connecting");

    try {
      ws = new WebSocket(url);
    } catch (cause) {
      options.onError(cause instanceof Error ? cause : new Error(String(cause)));
      scheduleReconnect();
      return;
    }

    ws.onopen = () => {
      backoffMs = initialBackoffMs;
      authenticated = false;
      subscribed = false;
      candleSubscribed = false;
      reliabilitySubscribed = false;
      options.onStatus("connected");

      if (pingTimer !== undefined) window.clearInterval(pingTimer);
      pingTimer = window.setInterval(() => {
        send({ action: "ping" });
      }, pingIntervalMs);
    };

    ws.onmessage = (event: MessageEvent<string>) => {
      try {
        const message = JSON.parse(event.data) as MarketSocketMessage;
        handleMessage(message);
      } catch (cause) {
        options.onError(
          new MT5ApiError("Invalid WebSocket JSON.", "INVALID_RESPONSE", cause),
        );
      }
    };

    ws.onerror = (event: Event) => {
      options.onError(new MT5ApiError("WebSocket error event.", "WS_ERROR", event));
    };

    ws.onclose = () => {
      if (pingTimer !== undefined) {
        window.clearInterval(pingTimer);
        pingTimer = undefined;
      }
      const wasSubscribed = subscribed;
      subscribed = false;
      ws = null;
      if (wasSubscribed) options.onStatus("unsubscribed");
      options.onStatus("disconnected");
      if (!closedByClient) scheduleReconnect();
    };
  };

  connect();

  return {
    close: () => {
      closedByClient = true;
      clearTimers();
      unsubscribe();
      unsubscribeCandles();
      unsubscribeReliability();
      if (ws) {
        ws.close(1000, "client shutdown");
        ws = null;
      }
      options.onStatus("closed");
    },
  };
}

/**
 * React hook usage example (in a client component):
 *
 * import { useEffect, useState } from "react";
 * import { createMarketSocket, type Quote } from "./nextjs_client";
 *
 * export function useQuotes() {
 *   const [quotes, setQuotes] = useState<Quote[]>([]);
 *
 *   useEffect(() => {
 *     const socket = createMarketSocket({
 *       symbols: ["XAUUSD", "EURUSD"],
 *       onQuote: (quote) =>
 *         setQuotes((current) => [quote, ...current].slice(0, 50)),
 *       onStatus: (status) => console.log("market socket:", status),
 *       onError: (error) => console.error("market socket:", error),
 *     });
 *     return () => socket.close();
 *   }, []);
 *
 *   return quotes;
 * }
 */
