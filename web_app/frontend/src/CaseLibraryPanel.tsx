import { t } from './i18n';
import { useEffect, useState, useRef } from 'react';
import axios from 'axios';
import { X, FolderPlus, Database, ExternalLink, Check, Archive, Pencil, Trash2 } from 'lucide-react';
import './caseLibrary.css';

const API = import.meta.env.VITE_API_BASE_URL || '';
const errorMessage = (error: any) => typeof error?.response?.data?.detail === 'string' ? error.response.data.detail : error.message || '操作失敗';

export default function CaseLibraryPanel({ onClose, isAdmin, initialArtifactId, onChanged, embedded = false, mode = 'personal' }: {
  onClose?: () => void; isAdmin: boolean; initialArtifactId?: string; onChanged?: () => void;
  embedded?: boolean; mode?: 'personal' | 'review';
}) {
  const reviewing = mode === 'review' && isAdmin;
  const [tab, setTab] = useState<'artifacts' | 'collections' | 'cases' | 'review'>(reviewing ? 'review' : initialArtifactId ? 'artifacts' : 'collections');
  const [data, setData] = useState<any>({ collections: [], customers: [], artifacts: [], cases: [], tags: [], requests: [] });
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [customerName, setCustomerName] = useState('');
  const [collectionName, setCollectionName] = useState('');
  const [creatingCollection, setCreatingCollection] = useState(false);
  const [customerLink, setCustomerLink] = useState('');
  const [editingCustomer, setEditingCustomer] = useState<string | null>(null);
  const [editedCustomerName, setEditedCustomerName] = useState('');
  const [deletingCustomer, setDeletingCustomer] = useState<string | null>(null);
  const [artifactId, setArtifactId] = useState(initialArtifactId || '');
  const [ruleIds, setRuleIds] = useState<string[]>([]);
  const [collectionIds, setCollectionIds] = useState<string[]>([]);
  const [confirmed, setConfirmed] = useState(false);
  const [reviewTags, setReviewTags] = useState<Record<string, string[]>>({});
  const [compatibility, setCompatibility] = useState<any>(null);
  const initializedArtifact = useRef('');
  const loadVersion = useRef(0);

  const load = async () => {
    const version = ++loadVersion.current;
    if (reviewing) {
      const [requests, tags] = await Promise.all([axios.get(`${API}/api/case-library/share-requests`), axios.get(`${API}/api/recommendation-tags`)]);
      if (version === loadVersion.current) setData((previous: any) => ({ ...previous, ...requests.data, ...tags.data }));
      return;
    }
    const responses = await Promise.all([
      axios.get(`${API}/api/case-library/collections`), axios.get(`${API}/api/case-library/artifacts`),
      axios.get(`${API}/api/case-library/cases`), axios.get(`${API}/api/recommendation-tags`),
    ]);
    if (version === loadVersion.current) setData((previous: any) => ({ ...previous, ...responses[0].data, ...responses[1].data, ...responses[2].data, ...responses[3].data }));
  };
  useEffect(() => { load().catch(error => setMessage(errorMessage(error))); }, []);
  useEffect(() => {
    const artifact = data.artifacts.find((item: any) => item.id === artifactId);
    if (!artifact || initializedArtifact.current === artifactId) return;
    initializedArtifact.current = artifactId;
    setRuleIds((artifact?.features || []).filter((item: any) => item.tolerance || (item.tolerance_config?.mode && item.tolerance_config.mode !== 'NONE')).map((item: any) => item.rule_id || item.id));
    setConfirmed(false);
  }, [artifactId, data.artifacts]);

  const execute = async (action: () => Promise<unknown>, success: string) => {
    setBusy(true); setMessage('');
    try { await action(); await load(); onChanged?.(); setMessage(success); }
    catch (error) { setMessage(errorMessage(error)); }
    finally { setBusy(false); }
  };
  const toggle = (values: string[], value: string) => values.includes(value) ? values.filter(item => item !== value) : [...values, value];
  const artifact = data.artifacts.find((item: any) => item.id === artifactId);
  const collectionForm = <form className="case-library-collection-form" onSubmit={event => { event.preventDefault(); execute(async () => {
    const [kind, id] = customerLink.split(':');
    const response = await axios.post(`${API}/api/case-library/collections`, { name: collectionName, private_customer_id: kind === 'private' ? id : null, customer_tag_id: kind === 'global' ? id : null });
    if (tab === 'artifacts') setCollectionIds(previous => [...new Set([...previous, response.data.id])]);
    setCollectionName(''); setCreatingCollection(false);
  }, '案例集已建立'); }}>
    <label>{t("案例集名稱")}<input aria-label={t("案例集名稱")} value={collectionName} onChange={event => setCollectionName(event.target.value)} placeholder={t("案例集／專案名稱")} required maxLength={160} /></label>
    <label>{t("指定客戶")}<select aria-label={t("案例集所屬客戶")} value={customerLink} onChange={event => setCustomerLink(event.target.value)}><option value="">{t("不指定客戶")}</option>
      <optgroup label={t("我的私人客戶")}>{data.customers.map((item: any) => <option key={item.id} value={`private:${item.id}`}>{item.name}</option>)}</optgroup>
      <optgroup label={t("公司全局客戶分類")}>{data.tags.filter((item: any) => item.dimension === 'CUSTOMER').map((item: any) => <option key={item.id} value={`global:${item.id}`}>{item.name}</option>)}</optgroup>
    </select></label><button disabled={busy}><FolderPlus size={15} />{t("建立案例集")}</button>
  </form>;

  const content = <section className={`case-library${embedded ? ' case-library-embedded' : ''}`} role={embedded ? 'region' : 'dialog'} aria-modal={embedded ? undefined : true} aria-label={reviewing ? t("公司共享審核") : t("我的推薦案例庫")}>
    <header><div><Database size={19} /><strong>{reviewing ? t("公司共享審核") : embedded ? t("私人客戶與案例集") : t("我的推薦案例庫")}</strong></div>{!embedded && <button aria-label={t("關閉案例庫")} onClick={onClose}><X size={18} /></button>}</header>
    {!reviewing && <><p className="case-library-note">{t("工程圖成果自動保存。只有你確認並加入的新版尺寸案例才會進入此推薦案例庫；既有圖面與舊個人紀錄不會被刪除或自動轉換。")}</p>
    <nav>{([['collections', '案例集與客戶'], ['artifacts', '從成果加入'], ['cases', '已加入案例']] as const).map(([id, label]) => <button key={id} aria-pressed={tab === id} onClick={() => setTab(id)}>{t(label)}</button>)}</nav></>}
    {message && <div className="case-library-message" role="status">{t(message)}</div>}
    <div className="case-library-content">
      {tab === 'collections' && <>
        <h3>{t("私人客戶")}</h3><p className="case-library-note">{t("僅自己可見，不會自動連結或公開至公司客戶。")}</p>
        <form onSubmit={event => { event.preventDefault(); execute(async () => { const response = await axios.post(`${API}/api/case-library/customers`, { name: customerName }); setCustomerName(''); setCustomerLink(`private:${response.data.id}`); }, '私人客戶已建立'); }}>
          <input aria-label={t("私人客戶名稱")} value={customerName} onChange={event => setCustomerName(event.target.value)} placeholder={t("私人客戶名稱")} required maxLength={160} /><button disabled={busy}>{t("建立私人客戶")}</button>
        </form>
        {data.customers.map((item: any) => <article key={item.id} data-customer-id={item.id} className="case-library-customer">
          {editingCustomer === item.id ? <form onSubmit={event => { event.preventDefault(); execute(async () => {
            await axios.patch(`${API}/api/case-library/customers/${item.id}`, { name: editedCustomerName }); setEditingCustomer(null);
          }, '私人客戶名稱已更新'); }}>
            <input aria-label={t("修改私人客戶名稱")} value={editedCustomerName} onChange={event => setEditedCustomerName(event.target.value)} required maxLength={160} autoFocus />
            <button disabled={busy}><Check size={14} />{t("儲存名稱")}</button><button type="button" disabled={busy} onClick={() => setEditingCustomer(null)}>{t("取消修改")}</button>
          </form> : <><strong>{item.name}</strong><div className="case-library-actions">
            <button disabled={busy} onClick={() => { setEditingCustomer(item.id); setEditedCustomerName(item.name); setDeletingCustomer(null); }}><Pencil size={14} />{t("修改名稱")}</button>
            <button disabled={busy} onClick={() => { setDeletingCustomer(item.id); setEditingCustomer(null); }}><Trash2 size={14} />{t("刪除客戶")}</button>
          </div></>}
          {deletingCustomer === item.id && <div className="case-library-delete-confirm" role="alert" aria-label={t("刪除私人客戶確認")}>
            <p>{t("確定刪除「")}{item.name}{t("」？關聯案例集將改為不指定客戶，既有案例與工程圖會保留。")}</p>
            <div className="case-library-actions"><button disabled={busy} onClick={() => execute(async () => {
              await axios.delete(`${API}/api/case-library/customers/${item.id}`); setDeletingCustomer(null);
              if (customerLink === `private:${item.id}`) setCustomerLink('');
            }, '私人客戶已刪除，案例集與原始成果保留')}>{t("確認刪除客戶")}</button><button disabled={busy} onClick={() => setDeletingCustomer(null)}>{t("取消刪除")}</button></div>
          </div>}
        </article>)}
        <h3>{t("建立案例集")}</h3>{collectionForm}
        {!data.customers.length && !data.tags.some((item: any) => item.dimension === 'CUSTOMER') && <p className="case-library-note">{t("尚無可選客戶。請先在上方建立私人客戶，或選擇不指定客戶；公司客戶分類由管理員建立。")}</p>}
        {data.collections.map((item: any) => <article key={item.id}><div><strong>{item.name}</strong><small>{item.case_count} {t("個尺寸案例 ·")} {item.private_customer_id ? t("私人客戶：{0}", [data.customers.find((customer: any) => customer.id === item.private_customer_id)?.name || '']) : item.customer_tag_id ? t("引用全局客戶分類，資料仍私人") : t("私人案例集")}</small></div>
          <button disabled={busy} onClick={() => execute(() => axios.patch(`${API}/api/case-library/collections/${item.id}`, { is_active: false }), '案例集已封存，原始成果保留')}><Archive size={14} />{t("封存")}</button></article>)}
      </>}
      {tab === 'artifacts' && <>
        <h3>{t("從已保存成果加入推薦案例")}</h3>
        <select aria-label={t("選擇產圖成果")} value={artifactId} onChange={event => setArtifactId(event.target.value)}><option value="">{t("請選擇產圖成果")}</option>
          {data.artifacts.map((item: any) => <option key={item.id} value={item.id}>{t(item.title) || item.part_id} · {new Date(item.created_at).toLocaleString()} {item.can_curate ? '' : t("（需新版重新產圖）")}</option>)}
        </select>
        {artifact && <>
          {!artifact.can_curate && <p className="case-library-warning">{t("此成果缺少新版特徵與來源版本證據，可保留查看；加入推薦前請以新版重新產圖。")}</p>}
          <div className="case-library-list">{artifact.features.map((item: any) => <label key={item.rule_id || item.id}><input type="checkbox" disabled={!artifact.can_curate || busy} checked={ruleIds.includes(item.rule_id || item.id)} onChange={() => setRuleIds(toggle(ruleIds, item.rule_id || item.id))} />
            <span>{item.name || item.rule_id || item.id}<small>{item.nominal_value} · {item.measurement_role || ''} · {item.tolerance || item.tolerance_config?.fit_class || item.tolerance_config?.mode || t("未設定公差")}</small></span></label>)}</div>
          <h4>{t("加入哪些案例集")}</h4><div className="case-library-list">{data.collections.map((item: any) => <label key={item.id}><input type="checkbox" checked={collectionIds.includes(item.id)} onChange={() => setCollectionIds(toggle(collectionIds, item.id))} />{item.name}</label>)}</div>
          {!data.collections.length && <p>{t("私人客戶是分類，案例集才是保存尺寸案例的位置。可直接在下方建立並選取。")}</p>}
          {!!data.collections.length && <button disabled={busy} onClick={() => setCreatingCollection(previous => !previous)}><FolderPlus size={14} />{t("新增案例集")}</button>}
          {(!data.collections.length || creatingCollection) && collectionForm}
          <p className="case-library-note">{t("同一來源、尺寸與公差重複加入會沿用同一筆案例。不同公差保留為不同版本，不會重複投票。")}</p>
          <label className="case-library-confirm"><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />{t("我已核對選取尺寸與圖面公差，同意作為未來推薦依據。")}</label>
          {artifact.can_curate && (!ruleIds.length || !collectionIds.length || !confirmed) && <p className="case-library-note">{!ruleIds.length ? t("請選取要加入的尺寸。") : !collectionIds.length ? t("請先選擇或建立案例集，才能加入案例庫。") : t("請勾選上方公差核對確認。")}</p>}
          <button className="case-library-primary" disabled={busy || !artifact.can_curate || !confirmed || !ruleIds.length || !collectionIds.length}
            onClick={() => execute(() => axios.post(`${API}/api/case-library/artifacts/${artifactId}/cases`, { confirmed, rule_ids: ruleIds, collection_ids: collectionIds }), '已加入推薦案例庫；重複尺寸沿用原案例')}><Check size={15} />{busy ? t("重新驗證新版幾何…") : t("驗證並加入我的案例庫")}</button>
        </>}
      </>}
      {tab === 'cases' && <>
        <h3>{t("已明確加入的新版尺寸案例")}</h3><p className="case-library-note">{t("每筆案例沿用歷史 ToleranceCase 格式。移出推薦不會刪除原始工程圖或已核准的共享快照。")}</p>
        <a className="case-library-link" href={`${API}/api/case-library/export`}><ExternalLink size={14} />{t("匯出為歷史案例庫相容 JSON")}</a>
        {!data.cases.length && <p>{t("尚未加入推薦案例。")}</p>}
        {data.cases.map((item: any) => <article key={item.id}><div><strong>{item.case.source_metadata.part_id} · {item.case.source_metadata.measurement_role}</strong>
          <small>{JSON.stringify(item.case.nominal_dimensions)} · {JSON.stringify(item.case.tolerance_config)}</small>
          <small>{item.collection_ids.map((id: string) => data.collections.find((collection: any) => collection.id === id)?.name || id).join('、')}</small></div>
          <div className="case-library-actions"><a href={`${API}/api/case-library/sources/${item.case.case_id}/pdf`} target="_blank" rel="noreferrer">{t("來源圖面")}</a>
          <button disabled={busy} onClick={() => execute(() => axios.post(`${API}/api/case-library/cases/${item.id}/share`), '已送出共享審核；核准前仍只有自己可用')}>{t("申請公司共享")}</button>
          <button disabled={busy} onClick={() => execute(() => axios.delete(`${API}/api/case-library/cases/${item.id}`), '案例已移出私人推薦範圍')}>{t("移出推薦")}</button></div></article>)}
      </>}
      {tab === 'cases' && data.has_more && <button disabled={busy} onClick={async () => {
        setBusy(true);
        try {
          const response = await axios.get(`${API}/api/case-library/cases`, { params: { offset: data.cases.length } });
          setData((previous: any) => ({ ...previous, cases: [...previous.cases, ...response.data.cases], has_more: response.data.has_more }));
        } catch (error) { setMessage(errorMessage(error)); } finally { setBusy(false); }
      }}>{t("載入更多案例")}</button>}
      {tab === 'review' && reviewing && <>
        <h3>{t("公司共享申請")}</h3><p className="case-library-warning">{t("核准會公開此尺寸案例及其來源圖面。私人客戶分類不會自動公開；請明確選擇公司分類標籤。")}</p>
        <button disabled={busy} onClick={() => execute(async () => { setCompatibility((await axios.get(`${API}/api/case-library/compatibility`)).data); }, '歷史相容性檢查完成，原檔未修改')}>{t("檢查既有歷史庫相容性")}</button>
        {compatibility && <p>{t("歷史")} {compatibility.historical_count} {t("筆；原可推薦")} {compatibility.eligible_before} {t("筆；新版契約可推薦")} {compatibility.eligible_after} {t("筆。無法確認者僅作待覆核證據，原檔保留。")}</p>}
        {!data.requests.length && <p>{t("沒有待審核申請。")}</p>}
        {data.requests.map((item: any) => <article key={item.id}><div><strong>{item.case.source_metadata.part_id} · {item.case.source_metadata.measurement_role}</strong><small>{JSON.stringify(item.case.tolerance_config)}</small>
          <a href={`${API}/api/case-library/sources/${item.case.case_id}/pdf`} target="_blank" rel="noreferrer">{t("原作者來源圖面")}</a>
          <div className="case-library-chips">{data.tags.map((tag: any) => <label key={tag.id}><input type="checkbox" checked={(reviewTags[item.id] || []).includes(tag.id)} onChange={() => setReviewTags({ ...reviewTags, [item.id]: toggle(reviewTags[item.id] || [], tag.id) })} />{tag.name}</label>)}</div></div>
          <div className="case-library-actions"><button disabled={busy} onClick={() => execute(() => axios.post(`${API}/api/case-library/share-requests/${item.id}/review`, { approve: true, tag_ids: reviewTags[item.id] || [] }), '案例已核准並發布公司共用快照')}>{t("核准發布")}</button>
          <button disabled={busy} onClick={() => execute(() => axios.post(`${API}/api/case-library/share-requests/${item.id}/review`, { approve: false }), '已拒絕申請，私人案例保留')}>{t("拒絕")}</button></div></article>)}
      </>}
    </div>
  </section>;
  return embedded ? content : <div className="case-library-backdrop">{content}</div>;
}
