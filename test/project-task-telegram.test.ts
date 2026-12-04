import { mkdirSync, mkdtempSync, realpathSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";

import { afterEach, expect, it, vi } from "vitest";

import * as audio from "../src/audio.js";
import type { AppServerTransport, EventListener, RpcRecord } from "../src/appserver-transport.js";
import { CodexHub } from "../src/codex-engine.js";
import { readConfiguration } from "../src/configuration.js";
import { EphemeralTextEditor } from "../src/ephemeral-text-editor.js";
import type { MemoryService } from "../src/memory-service.js";
import { parseProjectTask } from "../src/project-task.js";
import { AssistantDatabase, type AssistantJob } from "../src/storage.js";
import { TelegramApplication } from "../src/telegram-app.js";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("matches a complete project prefix and uses configured names without guessing ambiguous folders", () => {
  const home = "/home/owner";
  for (const [spoken, directory] of [
    ["«ТРЕНЕР В  КАРМАНЕ», Проверь экран!", "WORK/trenervkarmane"],
    ["где мои клиенты. Проверь экран!", "WORK/gde-moi-klienty"],
    ["помощник — Проверь экран!", "WORK/codex-telegram-assistant"],
    ["деньги. Проверь экран!", "WORK/gde-moi-dengi"],
    ["Где мои ученики. Проверь экран!", "WORK/gdeucheniki"],
    ["Тело в порядке. Проверь экран!", "WORK/telovporiadke"],
    ["Питание в кармане. Проверь экран!", "WORK/simplecal"],
    ["Мой сайт. Проверь экран!", "Documents/ChatGPT/ValBarko.ru"],
    ["Банк статей. Проверь экран!", "WORK/valentin-writing"],
    ["Вел Тревел. Проверь экран!", "Documents/WellTravelClub"],
    ["Диалоги. Проверь экран!", "WORK/dialogs"],
    ["ДДХ МореМолл. Проверь экран!", "WORK/ddxmoremall"],
    ["Личный (сайт): Проверь экран!", "WORK/site"],
  ]) {
    expect(parseProjectTask(spoken, home, { site: "Личный (сайт)", "gde-moi-dengi": "ДЕНЬГИ" })).toEqual({
      workspace: path.join(home, directory), prompt: "Проверь экран!",
    });
  }
  expect(parseProjectTask("помощники, проверь", home, {})).toBeUndefined();
  expect(parseProjectTask("Клиенты, проверь", home, { other: "Клиенты" })).toBe("ambiguous");
});

it("starts a separate Codex thread per voice task and attaches only explicitly replied images", async () => {
  const home = realpathSync(mkdtempSync(path.join(os.tmpdir(), "cta-project-task-")));
  const clients = path.join(home, "WORK", "gde-moi-klienty");
  const assistant = path.join(home, "WORK", "codex-telegram-assistant");
  mkdirSync(clients, { recursive: true });
  mkdirSync(assistant, { recursive: true });
  const database = new AssistantDatabase(path.join(home, "assistant.sqlite"));
  const configuration = readConfiguration(home, { HOME: home, TELEGRAM_BOT_TOKEN: "123:fake",
    TELEGRAM_ALLOWED_USER_IDS: "7", PROJECT_ALIASES_JSON: '{"gde-moi-klienty":"КЛИЕНТЫ"}' });
  const events = new Set<EventListener>();
  const calls: Array<{ method: string; payload: RpcRecord }> = [];
  let thread = 0;
  const transport = {
    listen(listener: EventListener) { events.add(listener); return () => { events.delete(listener); }; },
    answerRequestsFor() {},
    async close() {},
    async call(method: string, payload: RpcRecord) {
      calls.push({ method, payload });
      if (method === "thread/start") return { thread: { id: `task-${++thread}` }, cwd: payload.cwd };
      if (method === "turn/start") {
        const event = { threadId: payload.threadId, turn: { id: "turn", status: "completed" } };
        queueMicrotask(() => {
          for (const listener of events) {
            listener("item/agentMessage/delta", { ...event, turnId: "turn", delta: "Готово." });
            listener("turn/completed", event);
          }
        });
        return { turn: { id: "turn" } };
      }
      return {};
    },
  };
  const hub = new CodexHub(configuration, transport as unknown as AppServerTransport);
  const memory = { record: vi.fn(), upsertExternal: vi.fn() } as unknown as MemoryService;
  const app = new TelegramApplication(configuration, hub, database, memory);
  const worker = app as unknown as { executeAssistantJob(job: AssistantJob): Promise<string> };
  const bot = app.bot;
  bot.botInfo = { id: 42, is_bot: true, first_name: "Test", username: "test_bot" };
  const transcript = vi.spyOn(audio, "transcribeAudioDetailed");
  vi.spyOn(EphemeralTextEditor.prototype, "polishAssistantResponse").mockImplementation(async (source) => source);
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aJfkAAAAASUVORK5CYII=", "base64");
  vi.stubGlobal("fetch", vi.fn(async () => new Response(png)));
  vi.spyOn(console, "info").mockImplementation(() => undefined);
  const files: string[] = [];
  const messages: string[] = [];
  let outputId = 100;
  bot.api.config.use(async (_previous, method, payload) => {
    if (method === "getFile") {
      const { file_id } = payload as { file_id: string };
      files.push(file_id);
      return { ok: true, result: { file_id, file_unique_id: file_id, file_path: file_id } };
    }
    if (method === "sendMessage" || method === "editMessageText") {
      const { text } = payload as { text: string };
      messages.push(text);
      return { ok: true, result: { message_id: outputId++, chat: { id: 7, type: "private" }, date: 1, text } };
    }
    return { ok: true, result: true };
  });
  const message = (id: number, content: Record<string, unknown>) => ({
    message_id: id, date: 1, chat: { id: 7, type: "private" },
    from: { id: 7, is_bot: false, first_name: "Test" }, ...content,
  });
  const photo = (id: number, album: string, file_id: string) => message(id, {
    media_group_id: album, photo: [{ file_id, file_unique_id: file_id, width: 1, height: 1 }],
  });
  const handle = (input: ReturnType<typeof message>) => bot.handleUpdate({
    update_id: input.message_id, message: input,
  } as Parameters<typeof bot.handleUpdate>[0]);
  const run = async () => {
    const job = database.claimAssistantJob()!;
    const result = await worker.executeAssistantJob(job);
    database.completeAssistantJob(job.id, result);
  };

  try {
    database.saveConversation({ context: "7", threadId: "current", workspace: assistant, profileId: "default" });
    const lastImage = photo(2, "album", "screen-2.png");
    await handle(photo(1, "album", "screen-1.png"));
    await handle(lastImage);
    await handle(photo(3, "other-album", "unrelated.png"));
    const voice = { file_id: "voice.ogg", file_unique_id: "voice", duration: 1 };
    transcript.mockResolvedValue({ text: "Задача, где мои клиенты, проверь ошибку.", segments: [], engine: "fluid-audio" });
    await handle(message(4, { voice, reply_to_message: lastImage }));
    await handle(message(4, { voice, reply_to_message: lastImage }));
    expect(database.assistantJobCounts().queued).toBe(1);
    expect(messages).toContain("Проект «КЛИЕНТЫ». Создам новый чат Codex. Скриншотов в задаче: 2. Начинаю.");
    transcript.mockResolvedValue({ text: "Задача, помощник, проверь очередь.", segments: [], engine: "fluid-audio" });
    await handle(message(5, { voice }));
    transcript.mockResolvedValue({ text: "Задача, неизвестный проект, проверь очередь.", segments: [], engine: "fluid-audio" });
    await handle(message(6, { voice }));
    transcript.mockResolvedValue({ text: "Задача, помощник.", segments: [], engine: "fluid-audio" });
    await handle(message(7, { voice }));
    const screenshotFile = message(8, { document: { file_id: "original.png", mime_type: "image/png" } });
    await handle(screenshotFile);
    transcript.mockResolvedValue({ text: "Задача, помощник, проверь очередь.", segments: [], engine: "fluid-audio" });
    await handle(message(9, { voice, reply_to_message: screenshotFile }));
    expect(database.assistantJobCounts().queued).toBe(3);
    expect(messages.some((text) => text.includes("Не распознал название проекта"))).toBe(true);
    expect(messages.some((text) => text.includes("добавьте, что нужно сделать"))).toBe(true);

    await run();
    await run();
    await run();
    expect(files.filter((file) => file !== "voice.ogg")).toEqual(["screen-1.png", "screen-2.png", "original.png"]);
    expect(calls.filter(({ method }) => method === "thread/start").map(({ payload }) => [payload.cwd, payload.ephemeral]))
      .toEqual([[clients, false], [assistant, false], [assistant, false]]);
    const inputs = calls.filter(({ method }) => method === "turn/start").map(({ payload }) => payload);
    const image = { type: "image", url: `data:image/png;base64,${png.toString("base64")}` };
    expect(inputs).toMatchObject([
      { threadId: "task-1", input: [{ type: "text", text: expect.stringContaining("проверь ошибку.") }, image, image] },
      { threadId: "task-2", input: [{ type: "text", text: expect.stringContaining("проверь очередь.") }] },
      { threadId: "task-3", input: [{ type: "text", text: expect.stringContaining("проверь очередь.") }, image] },
    ]);
    expect(database.conversation("7")?.threadId).toBe("current");
    expect(database.claimAssistantJob()).toBeUndefined();
  } finally {
    hub.shutdown();
    database.close();
    rmSync(home, { recursive: true, force: true });
  }
});
