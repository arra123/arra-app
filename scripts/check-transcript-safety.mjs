// Whatever the computer sends, the agent screen gets data in the shapes it draws.
// 06.11 and 26.11: dialogs closed the app (role "notice", fields of other types).
//   node scripts/check-transcript-safety.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import ts from 'typescript';

const load = (file) => {
  const source = fs.readFileSync(new URL(`../src/ara/${file}`, import.meta.url), 'utf8');
  const output = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
  const api = {};
  new Function('exports', 'require', output)(api, () => ({}));
  return api;
};
const { cleanTranscript, cleanQuestion } = load('sanitize.ts');
const { parseMarkdown, markdownToPlain } = load('markdown.ts');

// every row comes out as user / assistant / steps with the fields the rows read
const weird = cleanTranscript({
  messages: [
    null, 7, 'text', [],
    { role: 'notice', text: 'Нет связи', act: { kind: 'error', title: 'Ошибка' } },
    { role: 'notice', act: { title: '' } },
    { role: 'user', text: null, images: null },
    { role: 'user', text: 5, images: ['/a.png', null, 3], videos: 'x' },
    { role: 'assistant', text: { a: 1 }, images: [null] },
    { role: 'assistant', text: 'ok', sites: null, took: 'long', ts: 'now' },
    { role: 'steps', items: null },
    { role: 'steps', items: [null, { text: null }, { icon: 3, text: 'Читает' }], more: 'x' },
    { role: 'tool', text: 'вывод' },
    { text: 'без роли' },
  ],
  plan: [null, { text: 'шаг', status: 'weird' }, { status: 'pending' }],
  needs: ['пароль', null, 4],
  agents: [null, { id: 'a1', description: null, mtime: 'x' }],
  question: { id: 'q', questions: [null, { question: 'Где?', options: [null, { label: 'Тут' }, { description: 'без ярлыка' }] }] },
  lastUser: 'x',
  access: 'full',
});
for (const m of weird.messages) {
  assert.ok(['user', 'assistant', 'steps'].includes(m.role), `role ${m.role}`);
  if (m.role === 'steps') {
    assert.ok(Array.isArray(m.items) && m.items.length);
    for (const item of m.items) assert.equal(typeof item.text, 'string');
  } else {
    assert.equal(typeof m.text, 'string');
    for (const list of [m.images, m.videos, m.sites || []]) assert.ok(Array.isArray(list) && list.every((p) => typeof p === 'string' && p));
    assert.ok(m.text || m.images.length || m.videos.length, 'empty row kept');
  }
  if ('ts' in m) assert.equal(typeof m.ts, 'number');
}
assert.deepEqual(weird.messages.map((m) => m.role), ['assistant', 'user', 'assistant', 'steps', 'assistant', 'assistant']);
assert.equal(weird.messages[0].text, '**Ошибка**\n\nНет связи');
assert.deepEqual(weird.plan, [{ text: 'шаг', status: 'pending' }]);
assert.deepEqual(weird.needs, ['пароль']);
assert.equal(weird.agents.length, 1);
assert.equal(weird.agents[0].description, '');
assert.equal(weird.question.questions.length, 1);
assert.deepEqual(weird.question.questions[0].options, [{ label: 'Тут', description: '' }]);
assert.equal(weird.lastUser, undefined);
assert.equal(weird.access, null);
assert.equal(cleanTranscript(null).messages.length, 0);
assert.equal(cleanTranscript({ messages: 'x' }).messages.length, 0);
assert.equal(cleanQuestion({ id: 'q', questions: [] }), null);
assert.ok(cleanTranscript({ messages: [{ role: 'assistant', text: 'я'.repeat(100_000) }] }).messages[0].text.length < 41_000);

// the Markdown parser never throws, whatever the agent wrote
const nasty = [
  '', '|', '||\n|-|', '| a |\n|---|\n| b | c | d |', '```', '```js\nunclosed', '~~~\n```\n~~~',
  '- \n  - \n    -', '1. a\n\n\n  2) b', '> > > deep', '**' + '*'.repeat(5000), '`'.repeat(999),
  '[x](', 'https://' + 'a'.repeat(10_000), '| ' + 'x | '.repeat(300) + '\n|' + '-|'.repeat(300),
  Array.from({ length: 3000 }, (_, i) => `| ${i} | ${'й'.repeat(i % 50)} |`).join('\n'),
  '\u0000‮\ud83d', '#'.repeat(10) + ' h', '- [x] done\n- [ ] todo', '***\n---\n___',
];
for (const text of nasty) {
  assert.doesNotThrow(() => parseMarkdown(text), `parse: ${JSON.stringify(text.slice(0, 40))}`);
  assert.equal(typeof markdownToPlain(text), 'string');
}
assert.equal(markdownToPlain('**Жирный** и `код`\n\n- один\n- два\n\n```sh\nls -la\n```'), 'Жирный и код\n\n• один\n• два\n\nls -la');
assert.equal(markdownToPlain('| a | b |\n|---|---|\n| 1 | 2 |'), 'a | b\n1 | 2');
console.log('Transcript safety: PASS (rows, fields, question, Markdown edge cases, copy text)');
