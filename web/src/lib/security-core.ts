export function normalizeOrigin(raw: string): string | null {
  try {
    const parsed = new URL(raw.trim());
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    return `${parsed.protocol}//${parsed.host.toLowerCase()}`;
  } catch {
    return null;
  }
}

export class SlidingWindowLimiter {
  private readonly maxRequests: number;
  private readonly windowMs: number;
  private readonly maxKeys: number;
  private readonly hits = new Map<string, number[]>();
  private checks = 0;

  constructor(maxRequests: number, windowMs: number, maxKeys = 5000) {
    this.maxRequests = Math.max(1, maxRequests);
    this.windowMs = Math.max(1000, windowMs);
    this.maxKeys = Math.max(16, maxKeys);
  }

  private evictExpired(cutoff: number, forceBound: boolean): void {
    for (const [k, bucket] of this.hits.entries()) {
      if (bucket.length === 0 || bucket[bucket.length - 1] <= cutoff) {
        this.hits.delete(k);
      }
    }
    if (forceBound) {
      while (this.hits.size >= this.maxKeys) {
        const oldestKey = this.hits.keys().next().value;
        if (oldestKey === undefined) break;
        this.hits.delete(oldestKey);
      }
    }
  }

  check(key: string): { allowed: boolean; retryAfterSeconds: number } {
    const normalizedKey = key.trim() || "anonymous";
    const now = Date.now();
    const cutoff = now - this.windowMs;
    this.checks += 1;

    const prev = this.hits.get(normalizedKey);
    if (prev !== undefined) {
      this.hits.delete(normalizedKey);
    } else if (this.hits.size >= this.maxKeys) {
      this.evictExpired(cutoff, true);
    }
    if (this.checks % 256 === 0 && this.hits.size > 0) {
      this.evictExpired(cutoff, false);
    }

    const bucket = (prev || []).filter((ts) => ts > cutoff);
    if (bucket.length >= this.maxRequests) {
      const retryAfterSeconds = Math.max(
        1,
        Math.ceil((bucket[0] + this.windowMs - now) / 1000)
      );
      this.hits.set(normalizedKey, bucket);
      return { allowed: false, retryAfterSeconds };
    }
    bucket.push(now);
    this.hits.set(normalizedKey, bucket);
    return { allowed: true, retryAfterSeconds: 0 };
  }

  get size(): number {
    return this.hits.size;
  }
}

export const authSessionLimiter = new SlidingWindowLimiter(
  Number(process.env.WEB_AUTH_RATE_LIMIT || "60") || 60,
  60_000
);
