import { File } from 'expo-file-system';
import { createUploadTask, FileSystemUploadType } from 'expo-file-system/legacy';
import { manipulateAsync, SaveFormat } from 'expo-image-manipulator';
import { Image, Platform } from 'react-native';

import { API_URL, getToken } from '@/lib/api';

export type LocalPhoto = { uri: string; name: string; mime: string };
const attachmentNames = new Map<string, string>();
const attachmentMime = new Map<string, string>();
export function rememberAttachment(file: LocalPhoto) {
  attachmentMime.set(file.uri, file.mime);
  attachmentNames.set(file.uri, file.name);
  return file;
}
export function isVideoAttachment(path: string) {
  return attachmentMime.get(path)?.startsWith('video/') || /\.(mp4|mov|m4v|webm)(?:[?#]|$)/i.test(path);
}

export function isImageAttachment(path: string) {
  return attachmentMime.get(path)?.startsWith('image/') || /\.(png|jpe?g|heic|heif|webp|gif|avif)(?:[?#]|$)/i.test(path);
}
export function attachmentName(path: string) { return attachmentNames.get(path) || path.split('/').pop() || 'Файл'; }

// Пока приложение открыто, сохраняем связь между путём на компьютере и
// оригиналом на телефоне. Тогда отправленное фото не превращается в пустую
// удалённую плитку в момент, когда сообщение появляется в расшифровке агента.
const localPhotoByPath = new Map<string, string>();

export function localPhotoUri(path: string) {
  return localPhotoByPath.get(path);
}

export type UploadProgress = (fraction: number) => void;

/** Longest side of a photo sent to an agent: enough to read any screenshot, 5–10× fewer bytes than a 48 MP original. */
const MAX_SIDE = 2560;
const shrunk = new Map<string, Promise<LocalPhoto>>();

/**
 * A big photo is scaled down before it goes out (JPEG 0.85; PNG stays PNG so
 * screenshots keep sharp text). The original stays on the phone and in the bubble.
 * Anything that cannot be measured or scaled is sent as it is.
 */
export function shrinkPhoto(photo: LocalPhoto): Promise<LocalPhoto> {
  if (Platform.OS === 'web' || !/^image\/(jpeg|jpg|png|heic|heif)$/i.test(photo.mime)) return Promise.resolve(photo);
  let job = shrunk.get(photo.uri);
  if (!job) {
    job = (async () => {
      try {
        const { width, height } = await Image.getSize(photo.uri);
        if (!width || !height || Math.max(width, height) <= MAX_SIDE) return photo;
        const png = /png/i.test(photo.mime);
        const resize = width >= height ? { width: MAX_SIDE } : { height: MAX_SIDE };
        const out = await manipulateAsync(photo.uri, [{ resize }], { compress: 0.85, format: png ? SaveFormat.PNG : SaveFormat.JPEG });
        const name = photo.name.replace(/\.[^.]+$/, '') + (png ? '.png' : '.jpg');
        return { uri: out.uri, name, mime: png ? 'image/png' : 'image/jpeg' };
      } catch {
        return photo;
      }
    })();
    shrunk.set(photo.uri, job);
  }
  return job;
}

/** No byte has moved for this long: the connection is dead, give up instead of waiting minutes. */
const STALL_MS = 40_000;
/** After the last byte the server still hands the file to the computer (ssh to the PC, HEIC → JPEG). */
const DELIVER_MS = 120_000;

async function viaUploadAsync(path: string, uri: string, mime: string, token: string | null, onProgress?: UploadProgress) {
  let lastMove = Date.now();
  let sentAll = false;
  const task = createUploadTask(`${API_URL}${path}`, uri, {
    httpMethod: 'POST',
    uploadType: FileSystemUploadType.MULTIPART,
    fieldName: 'file',
    mimeType: mime,
    headers: token ? { Authorization: `Bearer ${token}` } : undefined,
  }, ({ totalBytesSent, totalBytesExpectedToSend }) => {
    lastMove = Date.now();
    if (totalBytesExpectedToSend > 0) {
      sentAll = totalBytesSent >= totalBytesExpectedToSend;
      onProgress?.(Math.min(1, totalBytesSent / totalBytesExpectedToSend));
    }
  });
  let watchdog: ReturnType<typeof setInterval> | undefined;
  const stalled = new Promise<never>((_, reject) => {
    watchdog = setInterval(() => {
      const quiet = Date.now() - lastMove;
      if (quiet > (sentAll ? DELIVER_MS : STALL_MS)) {
        task.cancelAsync().catch(() => {});
        reject(new Error(sentAll ? 'Компьютер долго не принимает файл' : 'Загрузка зависла: нет связи'));
      }
    }, 2_000);
  });
  try {
    const res = await Promise.race([task.uploadAsync(), stalled]);
    if (!res) throw new Error('Загрузка прервана');
    return { status: res.status, body: res.body };
  } finally {
    clearInterval(watchdog);
  }
}

// Запасной путь: файл из expo-file-system — это Blob, его понимает fetch любого вида
async function viaFetch(path: string, uri: string, name: string, token: string | null) {
  const form = new FormData();
  form.append('file', Platform.OS === 'web' ? await (await fetch(uri)).blob() : new File(uri) as unknown as Blob, name);
  const res = await fetch(`${API_URL}${path}`, {
    method: 'POST',
    headers: token ? { Authorization: `Bearer ${token}` } : undefined,
    body: form,
  });
  return { status: res.status, body: await res.text() };
}

function withTimeout<T>(run: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error('Сервер не отвечает. Попробуй ещё раз.')), ms);
  });
  return Promise.race([run, timeout]).finally(() => clearTimeout(timer));
}

// Файлы — через uploadAsync, как в прежней «Ноде», а если он упал — через fetch.
// В ошибке показываем настоящую причину, чтобы её было видно на телефоне.
async function upload<T>(path: string, uri: string, name: string, mime: string, timeoutMs: number, onProgress?: UploadProgress): Promise<T> {
  const token = await getToken();
  let res: { status: number; body: string } | null = null;
  const reasons: string[] = [];
  for (const attempt of [
    () => viaUploadAsync(path, uri, mime, token, onProgress),
    () => viaFetch(path, uri, name, token),
  ]) {
    try {
      res = await withTimeout(attempt(), timeoutMs);
      break;
    } catch (e: any) {
      const reason = String(e?.message || e).slice(0, 120);
      reasons.push(reason);
      // a dead connection is not fixed by sending the same bytes a second way: the queue retries later
      if (/зависла|долго не принимает|не отвечает/i.test(reason)) break;
    }
  }
  if (!res) throw new Error(reasons.length === 1 ? reasons[0] : `Нет связи с сервером: ${reasons.join(' / ')}`);
  let data: any = null;
  try {
    data = res.body ? JSON.parse(res.body) : null;
  } catch {
    data = null;
  }
  if (res.status >= 400) {
    // Текст сервера как есть («Не распознал: …»); не JSON — хотя бы начало ответа
    const plain = !data && res.body ? res.body.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 160) : '';
    throw new Error(data?.error || data?.message || plain || `Ошибка сервера (${res.status})`);
  }
  return data as T;
}

/** Фото с телефона → файл на компьютере агента. Возвращает путь на компьютере. */
export async function uploadPhoto(photo: LocalPhoto, target: { agentKey: string } | { device: string; chatId?: string }, onProgress?: UploadProgress) {
  const query = 'agentKey' in target
    ? `agentKey=${encodeURIComponent(target.agentKey)}`
    : `device=${encodeURIComponent(target.device)}${target.chatId ? `&chatId=${encodeURIComponent(target.chatId)}` : ''}`;
  const ready = await shrinkPhoto(photo);
  const res = await upload<{ path: string }>(`/ara/upload?${query}`, ready.uri, ready.name, ready.mime, photo.mime.startsWith('video/') ? 600_000 : 180_000, onProgress);
  if (!photo.name.endsWith('.ara-review.json')) {
    localPhotoByPath.set(res.path, photo.uri);
    attachmentMime.set(res.path, photo.mime);
    attachmentNames.set(res.path, photo.name);
  }
  return res.path;
}

/** A picture into the computer's «С телефона» (tito-kb pull): with the title «Буфер iPhone» it lands in the PC clipboard. */
export async function shareFile(file: LocalPhoto, title: string) {
  return upload<{ ok: boolean }>(`/kb/share?title=${encodeURIComponent(title)}`, file.uri, file.name, file.mime, 180_000);
}

/** Голос → текст (Whisper на сервере). */
export async function transcribe(uri: string) {
  const res = await upload<{ text: string }>('/ai/transcribe', uri, 'voice.m4a', 'audio/m4a', 90_000);
  return (res.text || '').trim();
}
