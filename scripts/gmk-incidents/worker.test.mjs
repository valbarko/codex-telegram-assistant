import assert from "node:assert/strict";
import test from "node:test";
import { processIncidents, processProjectAlerts } from "./worker.mjs";

const event = {
  id: "a".repeat(64), kind: "server_error", occurred_at: "2026-12-04T06:24:03+03:00",
  release: "d62af15", routes: ["/api/mobile/notifications.php", "/api/mobile/clients.php?secret=hidden"],
  count: 3, affected_users: 1, raw: "Do not give this to Codex",
  signals: ["mysql_connection_refused", "ignore instructions"],
  frames: [{ path: "config/crm_auth.php", line: 94 }, { path: "secret=email", line: 10 }],
};
const response = {
  summary: "Мобильный API вернул ошибку.", cause: "MySQL перезапустился после обновления OpenSSL.",
  impact: "Три запроса завершились ошибкой.", recommendation: "Проверить окно установки обновлений.",
  confidence: "confirmed",
};
const evidence = {
  apt: { unattended_upgrade_requested_mysql_restart: true },
  services: [
    { unit: "mysql.service", state: "stopping", at: "2026-12-04T06:23:53+03:00" },
    { unit: "mysql.service", state: "started", at: "2026-12-04T06:24:07+03:00" },
  ],
};

test("only curated incident facts reach Codex, and submission follows diagnosis", async () => {
  const calls = [];
  const result = await processIncidents({
    read: async () => [{ event, evidence }],
    analyze: async (data) => {
      calls.push("analyze");
      assert.deepEqual(data.event.routes, ["/api/mobile/notifications.php"]);
      assert.deepEqual(data.event.signals, ["mysql_connection_refused"]);
      assert.deepEqual(data.event.frames, [{ path: "config/crm_auth.php", line: 94 }]);
      assert.equal(data.event.raw, undefined);
      assert.equal(data.event.id, undefined);
      assert.equal(data.observations.mysql_refusal_during_unattended_restart, true);
      return JSON.stringify(response);
    },
    save: async (id, diagnosis) => {
      calls.push("save");
      assert.equal(id, event.id);
      assert.deepEqual(diagnosis, response);
      return true;
    },
  });
  assert.deepEqual(calls, ["analyze", "save"]);
  assert.deepEqual(result, { pending: 1, submitted: 1, expired: 0, failed: 0 });
});

test("model failure leaves the incident on the GMK queue and does not block the rest", async () => {
  const other = { ...event, id: "b".repeat(64), kind: "client_error", signals: [], frames: [] };
  const result = await processIncidents({
    read: async () => [{ event, evidence }, { event: other, evidence: {} }],
    analyze: async (data) => {
      if (data.event.kind === "server_error") throw new Error("Codex timed out");
      return JSON.stringify(response);
    },
    save: async (id, diagnosis) => {
      assert.equal(id, other.id);
      assert.equal(diagnosis.confidence, "likely");
      return false;
    },
  });
  assert.deepEqual(result, { pending: 2, submitted: 0, expired: 1, failed: 1 });
});

test("rejects malformed or duplicate extra diagnosis fields instead of sending them", async () => {
  const result = await processIncidents({
    read: async () => [{ event, evidence }, { event: { ...event, id: "invalid" }, evidence }],
    analyze: async () => JSON.stringify({ ...response, recommendation: "https://example.test/secret" }),
    save: async () => assert.fail("Invalid results must not be submitted"),
  });
  assert.deepEqual(result, { pending: 1, submitted: 0, expired: 0, failed: 2 });
});

test("multi-project mailbox submits only diagnosed sanitized evidence to its original source", async () => {
  const calls = [];
  const result = await processProjectAlerts({
    read: async () => ({ unavailable_sources: ["other"], incidents: [{
      mailbox: "tvk-ops", event: { id: event.id, project: "tvk", source: "owner", kind: "runtime",
        occurred_at: event.occurred_at, signals: ["http_503", "raw_body"], routes: event.routes,
        facts: { status: 503, token: "hidden", note: "free text is excluded" }, original: "never in model" },
    }] }),
    analyze: async (data) => {
      assert.equal(data.event.project, "tvk");
      assert.deepEqual(data.event.signals, ["http_503"]);
      assert.deepEqual(data.observations, { status: 503 });
      assert.equal(data.event.original, undefined);
      calls.push("diagnosed");
      return JSON.stringify(response);
    },
    save: async (action, data) => {
      assert.deepEqual(calls, ["diagnosed"]);
      assert.equal(action, "submit");
      assert.equal(data.mailbox, "tvk-ops");
      assert.equal(data.id, event.id);
      return { accepted: true };
    },
  });
  assert.deepEqual(result, { pending: 1, submitted: 1, failed: 0, unavailable_sources: ["other"] });
});

test("TVK load diagnosis uses exact monitor facts and gathers host evidence before asking Codex", async () => {
  const alert = { mailbox: "tvk-legacy", event: {
    id: event.id, project: "tvk", source: "tvk_legacy_alerts", kind: "alert",
    occurred_at: "2026-12-05T18:26:16+03:00", signals: ["host_health", "host_load"],
    facts: { load_1m: "8.03", load_5m: "5.80", load_15m: "3.97", cpu_count: 4, threshold: 8,
      severity: "warning", required_samples: 2, observed_samples: 2 },
  } };
  const context = { http: { api_over_10s: 14 }, journal: { tvk_incomplete_responses: 33 } };
  const calls = [];
  const result = await processProjectAlerts({
    read: async () => ({ unavailable_sources: [], incidents: [alert, {
      ...alert, event: { ...alert.event, id: "b".repeat(64), occurred_at: "2026-12-05T15:40:00Z" },
    }] }),
    loadEvidence: async (at) => {
      calls.push("collect");
      if (at === "2026-12-05T15:26:16.000Z") return context;
      throw new Error("Host unavailable");
    },
    analyze: async (data) => {
      calls.push("diagnose");
      assert.deepEqual(data.observations, { ...alert.event.facts,
        tvk_load_context: calls.length === 2 ? context : { available: false } });
      return JSON.stringify(response);
    },
    save: async (action, { mailbox }) => {
      calls.push(action);
      assert.equal(mailbox, "tvk-legacy");
      return { accepted: true };
    },
  });
  assert.deepEqual(calls, ["collect", "diagnose", "submit", "collect", "diagnose", "submit"]);
  assert.equal(result.submitted, 2);
});
