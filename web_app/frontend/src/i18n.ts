import { useEffect, useSyncExternalStore } from 'react';
import { englishText } from './translations';

export type Language = 'zh-TW' | 'en';
const storageKey = 'cad-login-language';
let language: Language = 'zh-TW';
try { language = localStorage.getItem(storageKey) === 'en' ? 'en' : 'zh-TW'; }
catch { /* Keep the in-memory preference if browser storage is unavailable. */ }
const listeners = new Set<() => void>();

export function setLanguage(next: Language) {
  if (language === next) return;
  language = next;
  try { localStorage.setItem(storageKey, next); } catch { /* Switching still works. */ }
  listeners.forEach(listener => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  const sync = (event: StorageEvent) => {
    if (event.key !== storageKey && event.key !== null) return;
    const next = event.newValue === 'en' ? 'en' : 'zh-TW';
    if (language !== next) {
      language = next;
      listeners.forEach(notify => notify());
    }
  };
  window.addEventListener('storage', sync);
  return () => { listeners.delete(listener); window.removeEventListener('storage', sync); };
}

export function useLanguage() {
  const current = useSyncExternalStore(subscribe, () => language);
  useEffect(() => { document.documentElement.lang = current; }, [current]);
  return { language: current, setLanguage };
}

// Translate UI copy only; unknown text, filenames, and non-string values pass through.
// Template values are inserted after translation so user data is never translated.
export function t<T>(value: T, parameters: readonly unknown[] = []): T {
  if (typeof value !== 'string') return value;
  const translated = language === 'en' ? englishText[value] ?? value : value;
  if (!parameters.length) return translated as T;
  return translated.replace(/\{(\d+)\}/g, (placeholder, index: string) =>
    Number(index) < parameters.length ? String(parameters[Number(index)] ?? '') : placeholder,
  ) as T;
}
