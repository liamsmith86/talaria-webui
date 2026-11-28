import { html, useEffect, useState, Icon } from "./lib.js";
import { api } from "./api.js";
import { Dialog } from "./dialogs.js";
import { count, duration, numberValue } from "./content.js";
import { reasoningNames } from "./models.js";
import { compacted } from "./command-activity.js";
import { savedReasoning } from "./response-parts.js";
import { t, n, msg, formatNumber } from "./i18n.js";

function useDetails(path, enabled, initial = null) {
  const [result, set] = useState({ data: initial, busy: enabled, error: "" });
  useEffect(() => {
    let current = true;
    // Keep showing the last answer while revalidating, so the gauge doesn't blink each turn.
    // A different session or message mounts a new component and starts empty.
    set((result) => ({ ...result, busy: enabled, error: "" }));
    if (enabled)
      api(path)
        .then((data) => {
          if (current)
            set({ data: { ...initial, ...data }, busy: false, error: "" });
        })
        .catch((error) => {
          if (current)
            set({ data: initial, busy: false, error: error.message });
        });
    return () => {
      current = false;
    };
    // Initial details seed this request; object identity changes on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, enabled]);
  return result;
}

export function ResponseDetails({ session, message, enabled, onClose }) {
  const { data, busy, error } = useDetails(
    `/sessions/${encodeURIComponent(session)}/response?message_id=${message.id}`,
    enabled,
    {
      timestamp: message.timestamp,
      finish_reason: message.finish_reason,
      has_reasoning: !!savedReasoning(message),
      status:
        message.responseStatus === "cancelled"
          ? "interrupted"
          : message.responseStatus,
    },
  );
  const facts = [
    ...(data?.status === "interrupted" ? [[msg("Status"), t("Interrupted")]] : []),
    [msg("Model"), data?.model || t("Not reported")],
    [msg("Provider"), data?.provider || t("Not reported")],
    [
      msg("Reasoning setting"),
      reasoningNames[data?.reasoning] ? t(reasoningNames[data.reasoning]) :
        (data?.reasoning === "enabled" ? t("Enabled") : t("Not reported")),
    ],
    [
      msg("Reasoning text"),
      data?.has_reasoning || savedReasoning(message)
        ? t("Available")
        : t("Not shared"),
    ],
    [msg("Model call duration"), duration(data?.duration_seconds) || "—"],
    [
      msg("Finish reason"),
      data?.finish_reason?.replaceAll("_", " ") || t("Not reported"),
    ],
  ];
  return html`<${Dialog} title=${t("Response details")} className="usage-dialog" onClose=${onClose}>
    ${busy && html`<p class="field-help" role="status"><span class="spinner" /> ${t("Loading response details…")}</p>`}
    ${error && html`<p class="form-error" role="alert">${t(error)}</p>`}
    <dl class="usage-grid response-facts">${facts.map(
      ([label, value]) =>
        html`<div>
          <dt>${t(label)}</dt>
          <dd>${value}</dd>
        </div>`,
    )}</dl>
    ${
      data?.usage &&
      html`<div class="response-usage">
        <p class="detail-title">${t("Final model call")}</p>
        <dl class="usage-grid">
          ${[
            [msg("Input tokens"), data.usage.input_tokens],
            [msg("Output tokens"), data.usage.output_tokens],
            [msg("Cached input"), data.usage.cache_read_tokens],
            [msg("Reasoning tokens"), data.usage.reasoning_tokens],
          ].map(
            ([label, value]) =>
              html`<div>
                <dt>${t(label)}</dt>
                <dd>${count(value)}</dd>
              </div>`,
          )}
        </dl>
      </div>`
    }
  </${Dialog}>`;
}

export function ContextIndicator({ app }) {
  const stamp = app.lives[app.active]?.status || "saved";
  const enabled = !!app.caps.talaria_extensions?.context_usage;
  // The reply now ending the conversation keeps its usage after a rewind.
  const reply = app.history.findLast((row) => row?.role === "assistant");
  // No request has measured the compressed context until the next reply.
  const replyTime = Number(reply?.timestamp);
  const records = app.commands.session === app.active ? app.commands.records : [];
  const compressed = enabled && records.some((record) => compacted(record) &&
    !(Number(record.anchor ?? record.finished_at) < replyTime));
  const { data } = useDetails(
    `/sessions/${encodeURIComponent(app.active)}/context?turn=${encodeURIComponent(stamp)}` +
      `&head=${app.history.at(-1)?.id || 0}` +
      (Number.isSafeInteger(reply?.id) ? `&reply=${reply.id}` : "") +
      (compressed ? "&compressed=1" : ""),
    enabled,
  );
  const context = data?.context;
  const estimated = context?.estimated === true;
  // Older plugins know no size for the compressed context.
  if (compressed && !estimated) {
    const label = t("Context compressed · usage updates after the next reply");
    return html`<${Gauge} value="–" label=${label} detail=${label} />`;
  }
  const used = numberValue(context?.used),
    maximum = numberValue(context?.maximum);
  if (used === null) return null;
  if (!(maximum > 0))
    return html`<${Gauge} value=${n("{count} token", "{count} tokens", used)} label=${estimated
      ? n("About {count} token · estimated after compression", "About {count} tokens · estimated after compression", used)
      : n("{count} input token · last request", "{count} input tokens · last request", used)} />`;
  const percent = formatNumber(Math.min(1, used / maximum), { style: "percent", maximumFractionDigits: 0 });
  const values = { used: formatNumber(used) };
  // The request's whole input: instructions, tools and the conversation so far.
  const tokens = estimated
    ? n("About {used} / {count} token", "About {used} / {count} tokens", maximum, values)
    : n("{used} / {count} token", "{used} / {count} tokens", maximum, values);
  return html`<${Gauge} value=${percent} detail=${tokens}
    label=${t("{percent} context used · {tokens}", { percent, tokens })} />`;
}

// Hovering or focusing the gauge slides its detail out over the title, so nothing moves.
function Gauge({ value, label, detail }) {
  return html`<span class="context-indicator" role="img" aria-label=${label} tabindex=${detail ? 0 : undefined}>
    <${Icon} name="context" size=${18} /><span>${value}</span>
    ${detail && html`<span class="context-detail"><${Icon} name="context" size=${18} />${detail}</span>`}
  </span>`;
}
