import { Languages } from 'lucide-react';
import { useLanguage } from './i18n';

export default function LanguageToggle({ floating = false }: { floating?: boolean }) {
  const { language, setLanguage } = useLanguage();
  const label = language === 'zh-TW' ? '切換為英文' : 'Switch to Traditional Chinese';
  return <button type="button" onClick={() => setLanguage(language === 'zh-TW' ? 'en' : 'zh-TW')}
    aria-label={label} title={label}
    style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 7,
      height: floating ? 38 : 32, padding: '0 10px', border: '1px solid #3a3a3a',
      borderRadius: 4, background: '#171717', color: '#ddd', cursor: 'pointer', flexShrink: 0,
      ...(floating ? { position: 'fixed', top: 18, right: 18, zIndex: 1 } as const : {}),
    }}><Languages size={16} aria-hidden="true" />{language === 'zh-TW' ? 'English' : '繁體中文'}</button>;
}
