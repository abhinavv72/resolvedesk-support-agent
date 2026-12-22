/**
 * Unified diff (git diff / a model's patch) -> files with split and unified rows, ready to render like
 * GitLab or GitHub: line numbers on each side, deletions paired with additions, and the changed words inside
 * a paired line highlighted. Pure functions, no Angular.
 */

export interface Seg { text: string; hl: boolean }
export type LineType = 'ctx' | 'add' | 'del' | 'empty';
export interface Side { no: number | null; type: LineType; segs: Seg[] }

export type SplitRow =
  | { kind: 'hunk'; header: string }
  | { kind: 'line'; left: Side; right: Side };

export type UnifiedRow =
  | { kind: 'hunk'; header: string }
  | { kind: 'line'; oldNo: number | null; newNo: number | null; type: Exclude<LineType, 'empty'>; segs: Seg[] };

export type FileStatus = 'modified' | 'added' | 'deleted' | 'renamed';

export interface DiffFile {
  path: string;
  oldPath: string | null;
  status: FileStatus;
  additions: number;
  deletions: number;
  split: SplitRow[];
  unified: UnifiedRow[];
}

interface Pending { no: number | null; text: string }

const HUNK = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)$/;
const GIT_HEADER = /^diff --git a\/(.+?) b\/(.+)$/;

function plain(text: string): Seg[] {
  return text ? [{ text, hl: false }] : [];
}

/** Changed words of a paired -/+ line: common prefix and suffix stay plain, widened to whole words. */
export function inlineSegments(a: string, b: string): [Seg[], Seg[]] {
  let p = 0;
  while (p < a.length && p < b.length && a[p] === b[p]) p++;
  let s = 0;
  while (s < a.length - p && s < b.length - p && a[a.length - 1 - s] === b[b.length - 1 - s]) s++;
  const word = /\w/;
  while (p > 0 && (word.test(a[p - 1]) || word.test(b[p - 1]))) p--;
  while (s > 0 && (word.test(a[a.length - s]) || word.test(b[b.length - s]))) s--;
  const cut = (t: string): Seg[] => {
    const mid = t.slice(p, t.length - s);
    // When nearly the whole line changed, the line colour says enough: no word highlight.
    const whole = mid.trim().length > 0.8 * t.trim().length;
    return [
      { text: t.slice(0, p), hl: false },
      { text: mid, hl: !whole && mid.trim().length > 0 },
      { text: t.slice(t.length - s), hl: false },
    ].filter(x => x.text);
  };
  return [cut(a), cut(b)];
}

function newFile(path: string, oldPath: string | null = null): DiffFile {
  return { path, oldPath, status: 'modified', additions: 0, deletions: 0, split: [], unified: [] };
}

/** Pair a run of deletions with the run of additions after it, line by line. */
function flushBlock(file: DiffFile, dels: Pending[], adds: Pending[]): void {
  const delSegs = dels.map(d => plain(d.text));
  const addSegs = adds.map(a => plain(a.text));
  for (let i = 0; i < Math.min(dels.length, adds.length); i++) {
    [delSegs[i], addSegs[i]] = inlineSegments(dels[i].text, adds[i].text);
  }
  const empty: Side = { no: null, type: 'empty', segs: [] };
  for (let i = 0; i < Math.max(dels.length, adds.length); i++) {
    file.split.push({
      kind: 'line',
      left: i < dels.length ? { no: dels[i].no, type: 'del', segs: delSegs[i] } : empty,
      right: i < adds.length ? { no: adds[i].no, type: 'add', segs: addSegs[i] } : empty,
    });
  }
  // Unified view: the whole removed block, then the whole added block (as GitLab and GitHub show it).
  dels.forEach((d, i) => file.unified.push({ kind: 'line', oldNo: d.no, newNo: null, type: 'del', segs: delSegs[i] }));
  adds.forEach((a, i) => file.unified.push({ kind: 'line', oldNo: null, newNo: a.no, type: 'add', segs: addSegs[i] }));
  dels.length = 0;
  adds.length = 0;
}

function stripPrefix(p: string): string {
  return p.replace(/^[ab]\//, '').trim();
}

/** Parse a unified diff. Returns [] when the text is not a diff (the caller then shows it as is). */
export function parseUnifiedDiff(text: string): DiffFile[] {
  const lines = (text || '').replace(/\r\n?/g, '\n').split('\n');
  if (lines.length && lines[lines.length - 1] === '') lines.pop();
  const structured = lines.some(l => HUNK.test(l));
  return structured ? parseStructured(lines) : parseLoose(lines);
}

function parseStructured(lines: string[]): DiffFile[] {
  const files: DiffFile[] = [];
  let file: DiffFile | null = null;
  let inHunk = false;
  let oldNo = 0;
  let newNo = 0;
  const dels: Pending[] = [];
  const adds: Pending[] = [];
  const close = () => { if (file) flushBlock(file, dels, adds); };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const git = GIT_HEADER.exec(line);
    // A new file starts at "diff --git", or at a "--- x / +++ y" pair after a hunk (patches without git headers).
    const bareHeader = line.startsWith('--- ') && (lines[i + 1] ?? '').startsWith('+++ ');
    if (git || (bareHeader && (inHunk || !file))) {
      close();
      file = newFile(git ? git[2] : '', git && git[1] !== git[2] ? git[1] : null);
      files.push(file);
      inHunk = false;
      if (git) continue;
    }
    if (!file) continue;
    if (!inHunk) {
      if (line.startsWith('new file mode')) file.status = 'added';
      else if (line.startsWith('deleted file mode')) file.status = 'deleted';
      else if (line.startsWith('rename from ')) { file.oldPath = line.slice(12).trim(); file.status = 'renamed'; }
      else if (line.startsWith('rename to ')) { file.path = line.slice(10).trim(); file.status = 'renamed'; }
      else if (line.startsWith('--- ')) {
        const p = line.slice(4).trim();
        if (p === '/dev/null') file.status = 'added';
        else if (!file.path) file.path = stripPrefix(p);
        continue;
      } else if (line.startsWith('+++ ')) {
        const p = line.slice(4).trim();
        if (p === '/dev/null') file.status = 'deleted';
        else file.path = stripPrefix(p);
        continue;
      }
    }
    const h = HUNK.exec(line);
    if (h) {
      close();
      oldNo = +h[1];
      newNo = +h[2];
      const header = line.slice(0, line.indexOf('@@', 2) + 2) + (h[3] ? ' ' + h[3].trim() : '');
      file.split.push({ kind: 'hunk', header });
      file.unified.push({ kind: 'hunk', header });
      inHunk = true;
      continue;
    }
    if (!inHunk) continue;
    const c = line[0];
    const body = line.slice(1);
    if (c === '-') { dels.push({ no: oldNo++, text: body }); file.deletions++; }
    else if (c === '+') { adds.push({ no: newNo++, text: body }); file.additions++; }
    else if (c === '\\') { /* "\ No newline at end of file" */ }
    else if (c === ' ' || line === '') {
      close();
      const segs = plain(body);
      file.split.push({ kind: 'line', left: { no: oldNo, type: 'ctx', segs }, right: { no: newNo, type: 'ctx', segs } });
      file.unified.push({ kind: 'line', oldNo, newNo, type: 'ctx', segs });
      oldNo++;
      newNo++;
    }
  }
  close();
  return files.filter(f => f.path);
}

/** A loose patch: an optional file name line, then -/+/space lines, no @@ headers and so no line numbers. */
function parseLoose(lines: string[]): DiffFile[] {
  const body = lines.filter(l => /^[-+ ]/.test(l));
  if (!body.some(l => /^[-+]/.test(l))) return [];
  const nameLine = lines.find(l => l.trim() && !/^[-+]/.test(l));
  const file = newFile(nameLine?.trim() || 'Changed code');
  const dels: Pending[] = [];
  const adds: Pending[] = [];
  for (const line of lines) {
    if (line === nameLine) continue;
    const c = line[0];
    const text = line.slice(1).replace(/^ /, '');
    if (c === '-') { dels.push({ no: null, text }); file.deletions++; }
    else if (c === '+') { adds.push({ no: null, text }); file.additions++; }
    else if (c === ' ') {
      flushBlock(file, dels, adds);
      const segs = plain(text);
      file.split.push({ kind: 'line', left: { no: null, type: 'ctx', segs }, right: { no: null, type: 'ctx', segs } });
      file.unified.push({ kind: 'line', oldNo: null, newNo: null, type: 'ctx', segs });
    }
  }
  flushBlock(file, dels, adds);
  return [file];
}
