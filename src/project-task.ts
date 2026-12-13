import { stat } from "node:fs/promises";
import path from "node:path";

import { GrammyError, type Context } from "grammy";

import { AssistantJobBlockedError } from "./assistant-job-worker.js";

const PROJECTS = [
  { directory: "WORK/trenervkarmane", name: "Тренер в кармане", aliases: ["тренер", "твк"] },
  { directory: "WORK/gde-moi-klienty", name: "Где мои клиенты", aliases: ["клиенты", "гмк"] },
  { directory: "WORK/codex-telegram-assistant", name: "Помощник", aliases: [] },
  { directory: "WORK/gde-moi-dengi", name: "Где мои деньги", aliases: ["деньги", "гмд"] },
  { directory: "WORK/gdeucheniki", name: "УЧЕНИКИ", aliases: ["где мои ученики"] },
  { directory: "WORK/telovporiadke", name: "Тело в порядке", aliases: [] },
  { directory: "WORK/simplecal", name: "Питание в кармане", aliases: [] },
  { directory: "Documents/ChatGPT/ValBarko.ru", name: "ValBarko.ru", aliases: ["мой сайт"] },
  { directory: "WORK/valentin-writing", name: "Банк статей", aliases: [] },
  { directory: "Documents/WellTravelClub", name: "WellTravelClub", aliases: ["вел тревел"] },
  { directory: "WORK/dialogs", name: "ДИАЛОГИ", aliases: [] },
  { directory: "WORK/ddxmoremall", name: "ДДХ МореМолл", aliases: ["ддх море молл"] },
];

export function projectTaskName(workspace: string, labels: Readonly<Record<string, string>>): string {
  const folder = path.basename(workspace);
  return labels[workspace] || labels[folder] || PROJECTS.find((project) => path.basename(project.directory) === folder)?.name || folder;
}

export function parseProjectTask(content: string, home: string, labels: Readonly<Record<string, string>>):
  { workspace: string; prompt: string } | "ambiguous" | undefined {
  const root = path.join(home, "WORK");
  const aliases = new Map<string, Set<string>>();
  function add(alias: string, workspace: string): void {
    const key = alias.trim().toLocaleLowerCase("ru-RU").replace(/ё/g, "е").replace(/\s+/gu, " ");
    if (!key) return;
    const workspaces = aliases.get(key) ?? new Set<string>();
    workspaces.add(workspace);
    aliases.set(key, workspaces);
  }
  for (const project of PROJECTS) {
    const workspace = path.join(home, project.directory);
    for (const alias of [project.name, path.basename(project.directory), ...project.aliases]) add(alias, workspace);
  }
  for (const [folder, label] of Object.entries(labels)) {
    if (!path.isAbsolute(folder) && path.basename(folder) !== folder) continue;
    add(label, path.resolve(root, folder));
  }
  const source = content.trim();
  for (const [alias, workspaces] of [...aliases].sort(([left], [right]) => right.length - left.length)) {
    const pattern = alias.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replaceAll(" ", "\\s+");
    const match = new RegExp(`^[«"“]?${pattern}(?=$|[\u00bb"”\\s,.:;!?—–-])`, "iu")
      .exec(source.replace(/ё/giu, "е"));
    if (!match) continue;
    if (workspaces.size > 1) return "ambiguous";
    return { workspace: [...workspaces][0], prompt: source.slice(match[0].length).replace(/^[»"”\s,.:;!?—–-]+/u, "") };
  }
}

export async function projectTaskDirectoryExists(directory: string): Promise<boolean> {
  return stat(directory).then((entry) => entry.isDirectory(), () => false);
}

type TelegramMessage = NonNullable<Context["message"]>;

export function telegramImageFileId(message: Pick<TelegramMessage, "photo" | "document">): string | undefined {
  if (message.photo?.length) return message.photo.at(-1)?.file_id;
  return /^image\/(?:jpeg|png|webp)$/iu.test(message.document?.mime_type ?? "")
    ? message.document?.file_id : undefined;
}

/** Snapshot Telegram images as portable app-server inputs without exposing signed file URLs. */
export async function projectTaskImages(api: Pick<Context["api"], "getFile">, token: string,
  fileIds: readonly string[], maxBytes: number): Promise<string[]> {
  const images: string[] = [];
  let remaining = Math.min(maxBytes, 20 * 1024 * 1024);
  for (const fileId of fileIds) {
    const signal = AbortSignal.timeout(30_000);
    const file = await api.getFile(fileId, signal as Parameters<typeof api.getFile>[1]).catch((error: unknown) => {
      if (error instanceof GrammyError && error.error_code === 400) {
        if (/file is too big/i.test(error.description)) throw imageSizeError();
        throw new AssistantJobBlockedError("Telegram image is unavailable", "project_image_missing");
      }
      if (error instanceof GrammyError) throw new Error(`Telegram image lookup HTTP ${error.error_code}`);
      throw new Error("Telegram image lookup connection closed");
    });
    if (!file.file_path) throw new AssistantJobBlockedError("Telegram image path is missing", "project_image_missing");
    if (file.file_size !== undefined && file.file_size > remaining) throw imageSizeError();
    let response: Response;
    try {
      response = await fetch(`https://api.telegram.org/file/bot${token}/${file.file_path}`, { signal });
    } catch {
      // Fetch errors can include the token-bearing URL.
      throw new Error("Telegram image download connection closed");
    }
    if (!response.ok) {
      if (response.status === 429 || response.status >= 500) throw new Error(`Telegram image download HTTP ${response.status}`);
      throw new AssistantJobBlockedError("Telegram image download rejected", "project_image_missing");
    }
    const bytes = await readImage(response, remaining);
    remaining -= bytes.length;
    const mime = imageMime(bytes);
    if (!mime) throw new AssistantJobBlockedError("Unsupported Telegram image format", "project_image_format");
    images.push(`data:${mime};base64,${bytes.toString("base64")}`);
  }
  return images;
}

async function readImage(response: Response, maxBytes: number): Promise<Buffer> {
  const reader = response.body?.getReader();
  if (!reader) throw new AssistantJobBlockedError("Telegram image body is missing", "project_image_missing");
  const chunks: Uint8Array[] = [];
  let length = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read().catch(() => { throw new Error("Telegram image download connection closed"); });
      if (done) return Buffer.concat(chunks, length);
      length += value.length;
      if (length > maxBytes) {
        await reader.cancel().catch(() => undefined);
        throw imageSizeError();
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
}

function imageSizeError(): AssistantJobBlockedError {
  return new AssistantJobBlockedError("Telegram images exceed the job size limit", "project_image_size");
}

function imageMime(bytes: Buffer): string | undefined {
  if (bytes.subarray(0, 3).equals(Buffer.from([0xff, 0xd8, 0xff]))) return "image/jpeg";
  if (bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) return "image/png";
  if (bytes.toString("ascii", 0, 4) === "RIFF" && bytes.toString("ascii", 8, 12) === "WEBP") return "image/webp";
}
