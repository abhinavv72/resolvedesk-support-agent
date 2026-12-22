import { Injectable, signal } from '@angular/core';
import { Stage, SupportCase } from './models';

const cues = {
  created: { label: 'Case created', notes: [392, 523] },
  questions: { label: 'Questions ready', notes: [659, 523] },
  diagnosis: { label: 'Diagnosis ready', notes: [523, 659, 784] },
  error: { label: 'Something went wrong', notes: [220, 165] },
};

@Injectable({ providedIn: 'root' })
export class CaseSounds {
  private readonly key = 'platform.caseSounds';
  readonly enabled = signal(false);
  readonly notice = signal<{ text: string; problem: boolean } | null>(null);
  private dismiss?: number;
  private context?: AudioContext;
  private readonly stages = new Map<string, Stage>();

  constructor() {
    try { this.enabled.set(localStorage.getItem(this.key) === 'on'); } catch { /* private browsing */ }
  }

  toggle(confirm = true): void {
    this.enabled.update(on => !on);
    try { localStorage.setItem(this.key, this.enabled() ? 'on' : 'off'); } catch { /* session only */ }
    this.unlock();
    this.show(this.enabled() ? 'Sound on' : 'Sound off');
    if (confirm && this.enabled()) this.play(523, 659);
  }

  unlock(): void {
    if (!this.enabled() || !window.AudioContext) return;
    try {
      this.context ??= new AudioContext();
      if (this.context.state === 'suspended') void this.context.resume().catch(() => {});
    } catch { /* Audio is optional. */ }
  }

  created(id: string): void {
    this.stages.set(id, 'intake');
    this.cue('created');
  }

  observe({ caseId, stage }: SupportCase): void {
    const previous = this.stages.get(caseId);
    this.stages.set(caseId, stage);
    if (!previous || previous === stage) return;
    if (stage === 'needs_input') {
      this.cue('questions');
    }
    const diagnosed = (value: Stage) => value === 'diagnosed' || value === 'done';
    if (diagnosed(stage) && !diagnosed(previous)) {
      this.cue('diagnosis');
    }
    if (stage === 'failed') this.error();
  }

  error(): void {
    this.cue('error');
  }

  private cue(key: keyof typeof cues): void {
    this.show(cues[key].label, key === 'error');
    this.play(...cues[key].notes);
  }

  readonly samples = Object.values(cues);

  preview(index: number): void {
    this.unlock();
    this.play(...this.samples[index].notes);
  }

  private show(text: string, problem = false): void {
    clearTimeout(this.dismiss);
    this.notice.set({ text, problem });
    this.dismiss = window.setTimeout(() => this.notice.set(null), 2800);
  }

  private play(...notes: number[]): void {
    const ctx = this.context;
    if (!ctx || !this.enabled()) return;
    notes.forEach((hz, i) => {
      const start = ctx.currentTime + i * 0.095;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.frequency.value = hz;
      gain.gain.setValueAtTime(0, start);
      gain.gain.linearRampToValueAtTime(0.065, start + 0.012);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.21);
      osc.connect(gain).connect(ctx.destination);
      osc.start(start);
      osc.stop(start + 0.22);
    });
  }
}
