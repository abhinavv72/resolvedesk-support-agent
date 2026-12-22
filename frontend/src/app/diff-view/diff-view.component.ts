import { ChangeDetectionStrategy, Component, computed, input, signal } from '@angular/core';
import { DiffFile, FileStatus, parseUnifiedDiff } from './diff-parse';

/**
 * A code review style diff, like GitLab and GitHub: per changed file a header (path, status, +/- counts) and
 * the lines side by side (old left, new right) or unified, with line numbers and the changed words
 * highlighted. Text that is not a diff is shown as is.
 */
@Component({
  selector: 'app-diff-view',
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (files().length) {
      <div class="dv-bar">
        <span class="dv-summary">
          <strong>{{ files().length }} {{ files().length === 1 ? 'file' : 'files' }} changed</strong>
          <span class="dv-n-add">+{{ totals().additions }}</span>
          <span class="dv-n-del">−{{ totals().deletions }}</span>
        </span>
        <div class="dv-toggle" role="group" aria-label="Diff layout">
          <button type="button" [class.on]="mode() === 'split'" [attr.aria-pressed]="mode() === 'split'"
                  (click)="mode.set('split')">Split</button>
          <button type="button" [class.on]="mode() === 'unified'" [attr.aria-pressed]="mode() === 'unified'"
                  (click)="mode.set('unified')">Unified</button>
        </div>
      </div>

      @for (f of files(); track f.path) {
        <section class="dv-file" [attr.aria-label]="'Changes in ' + f.path">
          <button type="button" class="dv-file-head" (click)="toggle(f.path)"
                  [attr.aria-expanded]="!collapsed().has(f.path)">
            <span class="dv-caret" aria-hidden="true">{{ collapsed().has(f.path) ? '▸' : '▾' }}</span>
            <span class="dv-path" [title]="f.path">
              @if (f.oldPath) { <span class="dv-dir">{{ f.oldPath }} → </span> }
              <span class="dv-dir">{{ dir(f.path) }}</span><strong>{{ base(f.path) }}</strong>
            </span>
            @if (f.status !== 'modified') {
              <span class="dv-badge dv-badge-{{ f.status }}">{{ statusLabel(f.status) }}</span>
            }
            <span class="dv-counts">
              <span class="dv-n-add">+{{ f.additions }}</span>
              <span class="dv-n-del">−{{ f.deletions }}</span>
              <span class="dv-blocks" aria-hidden="true">
                @for (b of blocks(f); track $index) { <i class="dv-block-{{ b }}"></i> }
              </span>
            </span>
          </button>

          @if (!collapsed().has(f.path)) {
            @if (mode() === 'split') {
              <table class="dv-table dv-split">
                <caption class="visually-hidden">{{ f.path }}: old code on the left, new code on the right</caption>
                <colgroup><col class="dv-c-num"><col><col class="dv-c-num"><col></colgroup>
                <tbody>
                  @for (row of f.split; track $index) {
                    @if (row.kind === 'hunk') {
                      <tr class="dv-hunk"><td colspan="4">{{ row.header }}</td></tr>
                    } @else {
                      <tr>
                        <td class="dv-num dv-{{ row.left.type }}">{{ row.left.no }}</td>
                        <td class="dv-code dv-{{ row.left.type }}"><span class="dv-sign" aria-hidden="true">{{ sign(row.left.type) }}</span>@for (s of row.left.segs; track $index) {<span [class.dv-hl]="s.hl">{{ s.text }}</span>}@if (row.left.type === 'del') {<span class="visually-hidden"> (removed)</span>}</td>
                        <td class="dv-num dv-{{ row.right.type }} dv-mid">{{ row.right.no }}</td>
                        <td class="dv-code dv-{{ row.right.type }}"><span class="dv-sign" aria-hidden="true">{{ sign(row.right.type) }}</span>@for (s of row.right.segs; track $index) {<span [class.dv-hl]="s.hl">{{ s.text }}</span>}@if (row.right.type === 'add') {<span class="visually-hidden"> (added)</span>}</td>
                      </tr>
                    }
                  }
                </tbody>
              </table>
            } @else {
              <table class="dv-table dv-unified">
                <caption class="visually-hidden">{{ f.path }}: removed and added lines</caption>
                <colgroup><col class="dv-c-num"><col class="dv-c-num"><col></colgroup>
                <tbody>
                  @for (row of f.unified; track $index) {
                    @if (row.kind === 'hunk') {
                      <tr class="dv-hunk"><td colspan="3">{{ row.header }}</td></tr>
                    } @else {
                      <tr>
                        <td class="dv-num dv-{{ row.type }}">{{ row.oldNo }}</td>
                        <td class="dv-num dv-{{ row.type }}">{{ row.newNo }}</td>
                        <td class="dv-code dv-{{ row.type }}"><span class="dv-sign" aria-hidden="true">{{ sign(row.type) }}</span>@for (s of row.segs; track $index) {<span [class.dv-hl]="s.hl">{{ s.text }}</span>}@if (row.type !== 'ctx') {<span class="visually-hidden"> ({{ row.type === 'add' ? 'added' : 'removed' }})</span>}</td>
                      </tr>
                    }
                  }
                </tbody>
              </table>
            }
          }
        </section>
      }
    } @else {
      <pre class="diff">{{ diff() }}</pre>
    }
  `,
  styles: `
    :host {
      display: block;
      --dv-add-bg: #e6ffec; --dv-add-num: #ccffd8; --dv-add-hl: #abf2bc; --dv-add-ink: #1a7f37;
      --dv-del-bg: #ffebe9; --dv-del-num: #ffd7d5; --dv-del-hl: #ffb8b3; --dv-del-ink: #cf222e;
      --dv-hunk-bg: #ddf4ff; --dv-hunk-ink: #57606a; --dv-empty: #f6f8fa; --dv-line: #d0d7de;
      --dv-mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace;
    }
    .dv-bar { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
    .dv-summary { display: flex; gap: 8px; align-items: baseline; font-size: 14px; color: var(--ink); }
    .dv-n-add { color: var(--dv-add-ink); font-weight: 600; font-family: var(--dv-mono); font-size: 13px; }
    .dv-n-del { color: var(--dv-del-ink); font-weight: 600; font-family: var(--dv-mono); font-size: 13px; }
    .dv-toggle { display: inline-flex; border: 1px solid var(--dv-line); border-radius: 8px; overflow: hidden; }
    .dv-toggle button { font: inherit; font-size: 13px; font-weight: 600; padding: 5px 12px; min-height: 32px; border: 0;
                        background: var(--paper); color: var(--text); cursor: pointer; }
    .dv-toggle button + button { border-left: 1px solid var(--dv-line); }
    .dv-toggle button.on { background: var(--soft); color: var(--blue-ink); }
    .dv-toggle button:focus-visible, .dv-file-head:focus-visible { outline: 2px solid var(--focus); outline-offset: -2px; }

    .dv-file { border: 1px solid var(--dv-line); border-radius: 8px; overflow: hidden; background: var(--paper); }
    .dv-file + .dv-file { margin-top: 12px; }
    .dv-file-head { display: flex; align-items: center; gap: 8px; width: 100%; padding: 8px 12px; border: 0;
                    border-bottom: 1px solid var(--dv-line); background: var(--dv-empty); cursor: pointer; text-align: left;
                    font: inherit; font-size: 13px; color: var(--ink); position: sticky; top: 0; z-index: 1; }
    .dv-caret { color: var(--muted); width: 12px; flex: none; }
    .dv-path { font-family: var(--dv-mono); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
    .dv-dir { color: var(--muted); }
    .dv-badge { flex: none; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; }
    .dv-badge-added { background: var(--dv-add-num); color: var(--dv-add-ink); }
    .dv-badge-deleted { background: var(--dv-del-num); color: var(--dv-del-ink); }
    .dv-badge-renamed { background: var(--soft); color: var(--blue-ink); }
    .dv-counts { flex: none; display: inline-flex; align-items: center; gap: 6px; }
    .dv-blocks { display: inline-flex; gap: 1px; }
    .dv-blocks i { width: 8px; height: 8px; border-radius: 1px; background: var(--dv-line); }
    .dv-blocks i.dv-block-add { background: #2da44e; }
    .dv-blocks i.dv-block-del { background: #cf222e; }

    .dv-table { width: 100%; border-collapse: collapse; table-layout: fixed; font-family: var(--dv-mono); font-size: 12.5px; line-height: 20px; }
    .dv-c-num { width: 52px; }
    .dv-num { padding: 0 8px; text-align: right; color: var(--muted); user-select: none; vertical-align: top; background: var(--paper); }
    .dv-mid { border-left: 1px solid var(--dv-line); }
    .dv-code { padding: 0 10px 0 4px; white-space: pre-wrap; word-break: break-all; vertical-align: top; color: #1f2328; }
    .dv-sign { display: inline-block; width: 14px; color: var(--muted); user-select: none; }
    td.dv-add { background: var(--dv-add-bg); }
    td.dv-num.dv-add { background: var(--dv-add-num); color: var(--dv-add-ink); }
    td.dv-del { background: var(--dv-del-bg); }
    td.dv-num.dv-del { background: var(--dv-del-num); color: var(--dv-del-ink); }
    td.dv-add .dv-sign { color: var(--dv-add-ink); }
    td.dv-del .dv-sign { color: var(--dv-del-ink); }
    td.dv-empty { background: var(--dv-empty); }
    td.dv-add .dv-hl { background: var(--dv-add-hl); border-radius: 3px; }
    td.dv-del .dv-hl { background: var(--dv-del-hl); border-radius: 3px; }
    .dv-hunk td { background: var(--dv-hunk-bg); color: var(--dv-hunk-ink); padding: 4px 12px; font-size: 12px; }
    .dv-split td.dv-code:nth-child(2) { border-right: 1px solid var(--dv-line); }
    .visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
    @media print { .dv-bar, .dv-caret { display: none; } .dv-file-head { position: static; } }
  `,
})
export class DiffViewComponent {
  readonly diff = input.required<string>();

  protected readonly files = computed<DiffFile[]>(() => parseUnifiedDiff(this.diff()));
  protected readonly totals = computed(() => this.files().reduce(
    (t, f) => ({ additions: t.additions + f.additions, deletions: t.deletions + f.deletions }),
    { additions: 0, deletions: 0 }));
  /** Side by side on wide screens, one column on phones (the same choice GitLab makes). */
  protected readonly mode = signal<'split' | 'unified'>(
    typeof window !== 'undefined' && window.innerWidth < 900 ? 'unified' : 'split');
  protected readonly collapsed = signal<ReadonlySet<string>>(new Set());

  protected toggle(path: string): void {
    this.collapsed.update(s => {
      const next = new Set(s);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
  }

  protected dir(path: string): string {
    const i = path.lastIndexOf('/');
    return i < 0 ? '' : path.slice(0, i + 1);
  }

  protected base(path: string): string {
    return path.slice(path.lastIndexOf('/') + 1);
  }

  protected sign(type: string): string {
    return type === 'add' ? '+' : type === 'del' ? '−' : '';
  }

  protected statusLabel(status: FileStatus): string {
    return { added: 'New file', deleted: 'Deleted', renamed: 'Renamed', modified: '' }[status];
  }

  /** Five small blocks, green for added and red for removed lines, in proportion (like GitHub). */
  protected blocks(f: DiffFile): ('add' | 'del' | 'none')[] {
    const total = f.additions + f.deletions;
    if (!total) return ['none', 'none', 'none', 'none', 'none'];
    const add = Math.round((f.additions / total) * 5);
    const del = Math.min(5 - add, Math.max(f.deletions ? 1 : 0, Math.round((f.deletions / total) * 5)));
    const fixedAdd = Math.min(add, 5 - del);
    return [...Array(fixedAdd).fill('add'), ...Array(del).fill('del'), ...Array(5 - fixedAdd - del).fill('none')];
  }
}
