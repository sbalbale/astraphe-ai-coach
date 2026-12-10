import test from "node:test";
import assert from "node:assert/strict";
import {
  chooseSendFormat,
  extractText,
  inboundMeta,
  normalizeNumber,
  phoneFromSpaceId,
  senderNumber,
} from "./lib.mjs";

test("normalizeNumber", () => {
  assert.equal(normalizeNumber("+1 (555) 123-4567"), "+15551234567");
  assert.equal(normalizeNumber("5551234567"), null);
  assert.equal(normalizeNumber(null), null);
});

test("phoneFromSpaceId handles iMessage DM guids only", () => {
  assert.equal(phoneFromSpaceId("any;-;+15551234567"), "+15551234567");
  assert.equal(phoneFromSpaceId("iMessage;-;+15551234567"), "+15551234567");
  assert.equal(phoneFromSpaceId("SMS;-;+15551234567"), null);
  assert.equal(phoneFromSpaceId("+15551234567"), null);
  assert.equal(phoneFromSpaceId("any;+;chat123"), null);
});

test("extractText: text, reply, group; ignores reactions/media", () => {
  assert.equal(extractText({ type: "text", text: "hi" }), "hi");
  assert.equal(extractText({ type: "reply", content: { type: "text", text: "yo" } }), "yo");
  assert.equal(
    extractText({ type: "group", items: [{ content: { type: "text", text: "a" } }, { content: { type: "attachment" } }] }),
    "a"
  );
  assert.equal(extractText({ type: "reaction", emoji: "👍" }), "");
  assert.equal(extractText(null), "");
});

test("chooseSendFormat routes URLs through plain text", () => {
  assert.equal(chooseSendFormat("nice ride"), "markdown");
  assert.equal(chooseSendFormat("see https://example.com/x"), "text");
});

const NUM = "+15551234567";
const dm = (id = `any;-;${NUM}`) => ({ id, type: "dm", phone: "shared" });
const imsg = (address = NUM, service = "iMessage") => ({ sender: { id: address, address, service } });

test("senderNumber accepts a 1:1 iMessage chat from the same handle", () => {
  assert.equal(senderNumber(dm(), imsg()), NUM);
  assert.equal(senderNumber(dm(`iMessage;-;${NUM}`), imsg()), NUM);
  // Older payloads without sender/type still resolve from the chat guid.
  assert.equal(senderNumber({ id: `any;-;${NUM}` }, {}), NUM);
  assert.equal(senderNumber(undefined, { space: dm(), ...imsg() }), NUM);
});

test("senderNumber never trusts space.phone (that's our own Photon line)", () => {
  assert.equal(senderNumber({ phone: NUM }, {}), null);
  assert.equal(senderNumber({ id: "any;+;chat123", type: "group", phone: NUM }, imsg()), null);
});

test("senderNumber drops group chats, including flattened group items", () => {
  assert.equal(senderNumber({ id: "any;+;chat123", type: "group" }, imsg()), null);
  assert.equal(senderNumber({ id: "iMessage;+;chat123", type: "group" }, imsg()), null);
  // A space claiming "dm" with a group guid, or "group" with a DM guid, is dropped.
  assert.equal(senderNumber({ id: "any;+;chat123", type: "dm" }, imsg()), null);
  assert.equal(senderNumber({ id: `any;-;${NUM}`, type: "group" }, imsg()), null);
});

test("senderNumber drops SMS/RCS chats and senders", () => {
  assert.equal(senderNumber(dm(`SMS;-;${NUM}`), imsg()), null);
  assert.equal(senderNumber(dm(`RCS;-;${NUM}`), imsg()), null);
  assert.equal(senderNumber(dm(), imsg(NUM, "SMS")), null);
  assert.equal(senderNumber(dm(), imsg(NUM, "RCS")), null);
  assert.equal(senderNumber(dm(), imsg(NUM, "unknown")), null);
});

test("senderNumber drops a sender that doesn't match the chat's handle", () => {
  assert.equal(senderNumber(dm(), imsg("+15559999999")), null);
  assert.equal(senderNumber(dm(), imsg("someone@example.com")), null);
  assert.equal(senderNumber(dm("any;-;someone@example.com"), imsg("someone@example.com")), null);
});

test("inboundMeta forwards the chat facts for the backend's re-check", () => {
  assert.deepEqual(inboundMeta(dm(), imsg()), {
    chat_id: `any;-;${NUM}`,
    chat_type: "dm",
    service: "iMessage",
  });
  assert.deepEqual(inboundMeta(undefined, {}), { chat_id: null, chat_type: null, service: null });
});
