"use client";

import { FormEvent, useEffect, useState } from "react";
import Link from "next/link";
import { Send, ShieldCheck, Sparkles } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";

interface ChatTurn {
  role: "user" | "assistant";
  content: string;
  leadIds?: number[];
  grounded?: boolean;
}

const PROMPTS = [
  "Summarize the highest-opportunity leads in this workspace.",
  "Which leads have weak SEO or outdated platforms ready for a pitch?",
  "Draft an outreach angle for our top lead using only verified facts.",
];

function renderInlineBold(text: string) {
  return text.split(/(\*\*[^*]+\*\*)/g).map((part, idx) =>
    part.startsWith("**") && part.endsWith("**") && part.length > 4 ? (
      <strong key={idx} className="font-semibold text-slate-900">
        {part.slice(2, -2)}
      </strong>
    ) : (
      <span key={idx}>{part}</span>
    )
  );
}

export default function ChatPage() {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatTurn[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    apiClient
      .createChatSession()
      .then((res) => {
        if (active) setSessionId(res.session_id);
      })
      .catch(() => {
        // Ignored until first send creates session if needed.
      });
    return () => {
      active = false;
    };
  }, []);

  async function sendMessage(text: string) {
    const clean = text.trim();
    if (!clean || streaming) return;
    setError(null);
    setStreaming(true);
    setInput("");

    try {
      let activeSession = sessionId;
      if (!activeSession) {
        const created = await apiClient.createChatSession();
        activeSession = created.session_id;
        setSessionId(activeSession);
      }

      setMessages((prev) => [
        ...prev,
        { role: "user", content: clean },
        { role: "assistant", content: "" },
      ]);

      await apiClient.streamChatMessage(activeSession, clean, {
        onToken(chunk) {
          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last && last.role === "assistant") {
              copy[copy.length - 1] = { ...last, content: last.content + chunk };
            }
            return copy;
          });
        },
        onCitations(citations) {
          setMessages((prev) => {
            const copy = [...prev];
            const last = copy[copy.length - 1];
            if (last && last.role === "assistant") {
              copy[copy.length - 1] = {
                ...last,
                leadIds: citations.lead_ids,
                grounded: citations.grounded,
              };
            }
            return copy;
          });
        },
      });
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Chat stream failed.");
    } finally {
      setStreaming(false);
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void sendMessage(input);
  }

  return (
    <div className="flex min-h-[480px] h-[calc(100vh-8rem)] flex-col space-y-4">
      <div>
        <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">
          AI Strategist Chat
        </h1>
        <p className="mt-1 text-sm text-slate-600">
          Grounded assistant querying only real workspace lead intelligence and verified citations.
        </p>
      </div>

      <div className="flex flex-wrap gap-2">
        {PROMPTS.map((p) => (
          <button
            key={p}
            type="button"
            disabled={streaming}
            onClick={() => void sendMessage(p)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            <Sparkles className="h-3.5 w-3.5 text-blue-600" />
            {p}
          </button>
        ))}
      </div>

      <div className="flex-1 space-y-4 overflow-y-auto rounded-2xl border border-slate-200 bg-white p-5">
        {messages.length === 0 && (
          <div className="flex h-full items-center justify-center text-sm text-slate-400">
            Ask a question about your leads, tech stacks, or outreach angles...
          </div>
        )}
        {messages.map((msg, idx) => (
          <div
            key={`${msg.role}-${idx}`}
            className={`max-w-3xl rounded-2xl p-4 text-sm ${
              msg.role === "user"
                ? "ml-auto bg-slate-900 text-white"
                : "border border-slate-200 bg-slate-50 text-slate-800"
            }`}
          >
            <p className="whitespace-pre-wrap leading-relaxed">
              {msg.content
                ? msg.role === "assistant"
                  ? renderInlineBold(msg.content)
                  : msg.content
                : "..."}
            </p>
            {msg.role === "assistant" && msg.leadIds && msg.leadIds.length > 0 && (
              <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-slate-200 pt-2.5 text-xs">
                <span className="inline-flex items-center gap-1 font-semibold text-emerald-700">
                  <ShieldCheck className="h-3.5 w-3.5" />
                  {msg.grounded ? "Grounded Citations:" : "Retrieved Leads:"}
                </span>
                {msg.leadIds.map((lid) => (
                  <Link
                    key={lid}
                    href={`/app/leads/${lid}`}
                    className="rounded-md bg-white px-2.5 py-0.5 font-semibold text-blue-700 shadow-2xs hover:bg-blue-50"
                  >
                    Lead #{lid}
                  </Link>
                ))}
              </div>
            )}
          </div>
        ))}
      </div>

      {error && (
        <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {error}
        </p>
      )}

      <form onSubmit={handleSubmit} className="flex gap-3">
        <input
          aria-label="Chat message"
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask about high-opportunity leads, SEO gaps, or outreach pitches..."
          className="flex-1 rounded-xl border border-slate-300 bg-white px-4 py-2.5 text-sm outline-none focus:border-blue-600"
        />
        <button
          type="submit"
          disabled={streaming || !input.trim()}
          className="inline-flex items-center gap-2 rounded-xl bg-slate-900 px-5 py-2.5 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
        >
          <Send className="h-4 w-4" /> Send
        </button>
      </form>
    </div>
  );
}
