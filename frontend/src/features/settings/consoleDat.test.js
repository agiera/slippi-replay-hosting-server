import test, { beforeEach } from "node:test";
import assert from "node:assert/strict";

import { installBrowserGlobals } from "../../lib/api/testGlobals.js";
import {
  base64ToBytes,
  defaultNickname,
  readRememberedFtpServer,
  rememberFtpServer,
} from "./consoleDat.js";

let storage;

beforeEach(() => {
  storage = installBrowserGlobals();
});

test("base64ToBytes round-trips binary content", () => {
  const bytes = Uint8Array.from([0, 1, 127, 128, 254, 255, 65, 66, 67]);
  const encoded = btoa(String.fromCharCode(...bytes));
  assert.deepEqual(base64ToBytes(encoded), bytes);
});

test("base64ToBytes decodes an empty string to empty bytes", () => {
  assert.deepEqual(base64ToBytes(""), new Uint8Array(0));
});

test("defaultNickname truncates to the 32-byte nickname slot", () => {
  assert.equal(defaultNickname("Main Stadium"), "Main Stadium");
  assert.equal(defaultNickname("n".repeat(40)), "n".repeat(31));
  assert.equal(defaultNickname(""), "");
  assert.equal(defaultNickname(undefined), "");
});

test("ftp server is remembered across sessions", () => {
  assert.equal(readRememberedFtpServer(), "");
  rememberFtpServer("203.0.113.7");
  assert.equal(readRememberedFtpServer(), "203.0.113.7");
  assert.equal(storage.getItem("slippi.consoleDat.ftpServer"), "203.0.113.7");
  rememberFtpServer("");
  assert.equal(readRememberedFtpServer(), "203.0.113.7");
});