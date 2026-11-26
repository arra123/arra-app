// The computer's data in the shapes the screens expect. ara-transcript grows new
// kinds of rows and fields over time (06.11: role "notice" crashed the agent
// screen), and a render error in a release build closes the whole app. So every
// transcript and agent question passes through here before React sees it:
// unknown rows become plain assistant text, broken fields become empty ones.

import type { AgentQuestion, PlanItem, StepItem, SubAgent, Transcript, TranscriptMessage } from './types';

const obj = (v: unknown): Record<string, any> | null => (v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, any>) : null);
const str = (v: unknown): string => (typeof v === 'string' ? v : typeof v === 'number' ? String(v) : '');
const num = (v: unknown): number | undefined => (typeof v === 'number' && Number.isFinite(v) ? v : undefined);
const strs = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string' && !!x) : []);

/** Very long rows (command output pasted into the chat) cost seconds of layout on the phone. */
const MAX_TEXT = 40_000;
const cut = (text: string) => (text.length > MAX_TEXT ? `${text.slice(0, MAX_TEXT)}\n\n…(обрезано)` : text);

export function cleanMessage(raw: unknown): TranscriptMessage | null {
  const m = obj(raw);
  if (!m) return null;
  const ts = num(m.ts);
  if (m.role === 'steps') {
    const items: StepItem[] = (Array.isArray(m.items) ? m.items : [])
      .map((item: unknown) => obj(item))
      .filter((item: Record<string, any> | null): item is Record<string, any> => !!item)
      .map((item: Record<string, any>) => ({ icon: typeof item.icon === 'string' ? item.icon : undefined, text: cut(str(item.text)) }));
    if (!items.length) return null;
    const more = num(m.more);
    return { role: 'steps', items, ...(more ? { more } : {}), ...(ts ? { ts } : {}) };
  }
  let text = cut(str(m.text));
  const images = strs(m.images);
  const videos = strs(m.videos);
  if (m.role === 'user') {
    if (!text && !images.length && !videos.length) return null;
    return { role: 'user', text, images, videos, ...(ts ? { ts } : {}) };
  }
  if (m.role !== 'assistant') {
    // a row kind this build does not know ("notice": errors, /model, /context…)
    const title = str(obj(m.act)?.title);
    text = [title ? `**${title}**` : '', text.trim()].filter(Boolean).join('\n\n');
  }
  if (!text && !images.length && !videos.length) return null;
  const took = m.role === 'assistant' ? num(m.took) : undefined;
  return { role: 'assistant', text, images, videos, sites: strs(m.sites), ...(ts ? { ts } : {}), ...(took ? { took } : {}) };
}

export function cleanQuestion(raw: unknown): AgentQuestion | null {
  const q = obj(raw);
  if (!q || !str(q.id)) return null;
  const questions = (Array.isArray(q.questions) ? q.questions : [])
    .map((item: unknown) => obj(item))
    .filter((item: Record<string, any> | null): item is Record<string, any> => !!item)
    .map((item: Record<string, any>) => ({
      question: str(item.question),
      header: str(item.header),
      multi: item.multi === true,
      options: (Array.isArray(item.options) ? item.options : [])
        .map((o: unknown) => obj(o))
        .filter((o: Record<string, any> | null): o is Record<string, any> => !!o && !!str(o.label))
        .map((o: Record<string, any>) => ({ label: str(o.label), description: str(o.description) })),
    }))
    .filter((item: { question: string; options: unknown[] }) => item.question || item.options.length);
  if (!questions.length) return null;
  return { ...q, id: str(q.id), answerVia: q.answerVia === 'message' ? 'message' : q.answerVia === 'menu' ? 'menu' : undefined, questions };
}

const PLAN_STATUS: PlanItem['status'][] = ['completed', 'in_progress', 'pending'];

export function cleanTranscript(raw: unknown): Transcript {
  const d = obj(raw) || {};
  const messages = (Array.isArray(d.messages) ? d.messages : []).map(cleanMessage).filter((m): m is TranscriptMessage => !!m);
  const plan: PlanItem[] = (Array.isArray(d.plan) ? d.plan : [])
    .map((p: unknown) => obj(p))
    .filter((p: Record<string, any> | null): p is Record<string, any> => !!p && !!str(p.text))
    .map((p: Record<string, any>) => ({ text: str(p.text), status: PLAN_STATUS.includes(p.status) ? p.status : 'pending' }));
  const agents: SubAgent[] = (Array.isArray(d.agents) ? d.agents : [])
    .map((a: unknown) => obj(a))
    .filter((a: Record<string, any> | null): a is Record<string, any> => !!a && !!str(a.id))
    .map((a: Record<string, any>) => ({
      ...a,
      id: str(a.id),
      file: str(a.file),
      description: str(a.description),
      type: str(a.type),
      mtime: num(a.mtime) || 0,
      active: a.active === true,
    }));
  const access = obj(d.access);
  return {
    ...d,
    access: access ? { sandbox: str(access.sandbox) || undefined, approval: str(access.approval) || undefined } : null,
    effort: str(d.effort) || undefined,
    model: str(d.model) || undefined,
    lastUser: num(d.lastUser),
    last: num(d.last),
    messages,
    plan,
    needs: strs(d.needs),
    agents,
    question: cleanQuestion(d.question),
  };
}
