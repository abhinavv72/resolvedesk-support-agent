import { Directive, ElementRef, OnDestroy, inject, input, effect } from '@angular/core';

@Directive({ selector: '[countUp]' })
export class CountUp implements OnDestroy {
  readonly countUp = input.required<number>();
  private readonly node = inject(ElementRef<HTMLElement>).nativeElement;
  private frame = 0;

  constructor() {
    effect(() => {
      const end = this.countUp();
      const initial = Number(this.node.textContent);
      cancelAnimationFrame(this.frame);
      if (matchMedia('(prefers-reduced-motion: reduce)').matches || initial === end) {
        this.node.textContent = String(end);
        return;
      }
      const start = performance.now();
      const tick = (now: number) => {
        const t = Math.min(1, Math.max(0, now - start) / 320);
        this.node.textContent = String(Math.round(initial + (end - initial) * t));
        if (t < 1) this.frame = requestAnimationFrame(tick);
      };
      this.frame = requestAnimationFrame(tick);
    });
  }

  ngOnDestroy(): void { cancelAnimationFrame(this.frame); }
}
