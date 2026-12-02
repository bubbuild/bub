import { inView } from 'motion';

type InViewOptions = Parameters<typeof inView>[2];

export interface ViewportLoopController {
  start: () => void;
  stop: () => void;
  /** Render a static fallback when `prefers-reduced-motion: reduce` is active. */
  showStatic?: () => void;
  /** Tear down extra listeners owned by the caller. */
  destroy?: () => void;
}

export interface ViewportLoopOptions {
  margin?: NonNullable<InViewOptions>['margin'];
  setup: (element: HTMLElement) => ViewportLoopController | void;
}

const cleanups = new Map<string, () => void>();
const bound = new Set<string>();

/**
 * Mounts an in-view animation loop with automatic pause/resume on
 * `prefers-reduced-motion`, tab visibility changes, and Astro page loads.
 */
export function mountViewportLoop(selector: string, options: ViewportLoopOptions): void {
  const init = () => {
    cleanups.get(selector)?.();
    cleanups.delete(selector);

    const element = document.querySelector<HTMLElement>(selector);
    if (!element) return;

    const controller = options.setup(element);
    if (!controller) return;

    const reduceMotionMql = window.matchMedia('(prefers-reduced-motion: reduce)');
    let isInView = false;
    let isRunning = false;

    const sync = () => {
      if (reduceMotionMql.matches) {
        if (isRunning) {
          controller.stop();
          isRunning = false;
        }
        controller.showStatic?.();
        return;
      }

      const shouldRun = isInView && document.visibilityState !== 'hidden';
      if (shouldRun && !isRunning) {
        isRunning = true;
        controller.start();
      } else if (!shouldRun && isRunning) {
        isRunning = false;
        controller.stop();
      }
    };

    const stopInView = inView(
      element,
      () => {
        isInView = true;
        sync();
        return () => {
          isInView = false;
          sync();
        };
      },
      options.margin ? { margin: options.margin } : undefined,
    );

    reduceMotionMql.addEventListener('change', sync);
    document.addEventListener('visibilitychange', sync);
    if (reduceMotionMql.matches) controller.showStatic?.();

    cleanups.set(selector, () => {
      stopInView();
      reduceMotionMql.removeEventListener('change', sync);
      document.removeEventListener('visibilitychange', sync);
      isInView = false;
      if (isRunning) {
        isRunning = false;
        controller.stop();
      }
      controller.destroy?.();
    });
  };

  init();
  if (!bound.has(selector)) {
    document.addEventListener('astro:page-load', init);
    bound.add(selector);
  }
}
