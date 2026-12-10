// Pure helpers for the bridge, kept separate from index.mjs so `node --test` can
// exercise them without a Photon connection.

// 1:1 chat guids are `<service>;-;<handle>`; group chats use `;+;` (spectrum-ts'
// chatTypeFromGuid). Only the service-agnostic `any` and `iMessage` prefixes count:
// an `SMS;-;`/`RCS;-;` chat's caller ID isn't verified by Apple and can be spoofed.
const DM_CHAT_GUID_RE = /^(?:any|iMessage);-;(\+\d{6,15})$/;
const E164_RE = /^\+\d{6,15}$/;
const URL_RE = /https?:\/\/[^\s)'"<>]+/i;

export function normalizeNumber(raw) {
  if (!raw) return null;
  const cleaned = String(raw).replace(/[\s\-().]/g, "");
  return E164_RE.test(cleaned) ? cleaned : null;
}

// The other party of a 1:1 iMessage chat guid (`any;-;+1555...` or
// `iMessage;-;+1555...`), else null (groups, SMS/RCS chats, email handles).
export function phoneFromSpaceId(spaceId) {
  if (typeof spaceId !== "string") return null;
  const m = spaceId.match(DM_CHAT_GUID_RE);
  return m ? m[1] : null;
}

// Plain text of a message body: a text content, or the text parts of a
// text+attachment group. Anything else (reactions, receipts, media-only) -> "".
export function extractText(content) {
  if (!content || typeof content !== "object") return "";
  if (content.type === "text") return content.text || "";
  if (content.type === "reply") return extractText(content.content);
  if (content.type === "group") {
    return (Array.isArray(content.items) ? content.items : [])
      .map((item) => extractText(item?.content))
      .filter(Boolean)
      .join("\n");
  }
  return "";
}

// spectrum-ts' markdown() builder can 500 on raw URLs, and iMessage auto-links
// plain URLs anyway, so URL-bearing replies go out as plain text.
export function chooseSendFormat(text) {
  return URL_RE.test(String(text)) ? "text" : "markdown";
}

// Sender identity for an inbound event, or null when it can't be trusted.
//
// In spectrum-ts, `space.phone` is OUR Photon line ("shared" in shared mode), not the
// person texting, so it's never used here. The chat identifies the sender: `space.id`
// is the chat guid and `space.type` is "dm" or "group". Accepted only:
//   - a 1:1 chat (type "dm" and a `;-;` guid; `;+;` group chats are dropped),
//   - on iMessage (an `any;-;` or `iMessage;-;` guid; SMS/RCS chats are dropped),
//   - whose message sender, when the SDK reports one, is the same handle and came
//     over iMessage (sender.service "SMS", "RCS" or "unknown" is dropped).
// `flattenGroups` in index.mjs splits multi-part *content* (text + photo) into items,
// not group chats; each item keeps its chat's space, so the same check applies.
export function senderNumber(space, message) {
  const s = space && typeof space === "object" ? space : message?.space;
  if (!s || typeof s !== "object") return null;
  if (s.type !== undefined && s.type !== "dm") return null;
  const peer = phoneFromSpaceId(s.id);
  if (!peer) return null;

  const sender = message?.sender;
  if (sender && typeof sender === "object") {
    if (sender.service !== undefined && sender.service !== "iMessage") return null;
    const handle = sender.address ?? sender.id;
    if (handle !== undefined && handle !== "" && normalizeNumber(handle) !== peer) return null;
  }
  return peer;
}

// Chat facts forwarded to the backend so it can re-check them (messaging router).
export function inboundMeta(space, message) {
  const s = space && typeof space === "object" ? space : message?.space;
  return {
    chat_id: typeof s?.id === "string" ? s.id : null,
    chat_type: typeof s?.type === "string" ? s.type : null,
    service: typeof message?.sender?.service === "string" ? message.sender.service : null,
  };
}
