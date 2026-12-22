import { Component, inject, signal, OnDestroy } from '@angular/core';
import { CaseSounds } from '../core/case-sounds';

@Component({
  selector: 'app-case-preview',
  template: `
    <section class="demo-strip" aria-label="Case notification preview">
      <div class="stack" aria-hidden="true" [class.playing]="step() >= 0">
        <i></i><i></i><i></i>
      </div>
      <div class="demo-title">
        <strong aria-live="polite">{{ step() < 0 ? 'Preview case alerts' : sounds.samples[step()].label }}</strong>
        <small>{{ step() < 0 ? 'Try the four alerts without creating a case.' : 'Preview · ' + (step() + 1) + ' of 4' }}</small>
      </div>
      <div class="stages" aria-hidden="true">
        @for (item of sounds.samples; track item.label; let i = $index) {
          <span [class.active]="step() === i">{{ labels[i] }}</span>
        }
      </div>
      <button type="button" class="btn" (click)="toggle()">
        {{ step() >= 0 ? '■ Stop preview' : sounds.enabled() ? '▶ Play preview' : '▶ Enable sound & play' }}
      </button>
    </section>
  `,
})
export class CasePreview implements OnDestroy {
  protected readonly sounds = inject(CaseSounds);
  protected readonly labels = ['Created', 'Questions', 'Diagnosis', 'Error'];
  protected readonly step = signal(-1);
  private timer?: number;

  protected toggle(): void {
    if (this.step() >= 0) {
      this.stop();
      return;
    }
    if (!this.sounds.enabled()) this.sounds.toggle(false);
    this.next(0);
  }

  private next(index: number): void {
    if (!this.sounds.enabled() || index >= this.labels.length) {
      this.stop();
      return;
    }
    this.step.set(index);
    this.sounds.preview(index);
    this.timer = window.setTimeout(() => this.next(index + 1), 1250);
  }

  private stop(): void {
    clearTimeout(this.timer);
    this.step.set(-1);
  }

  ngOnDestroy(): void { this.stop(); }
}
