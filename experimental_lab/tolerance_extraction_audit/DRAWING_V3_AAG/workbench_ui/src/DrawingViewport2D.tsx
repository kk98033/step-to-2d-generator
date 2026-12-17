import { useEffect, useState } from 'react';
import {
  AlertCircle,
  ArrowLeft,
  CheckCircle2,
  Columns2,
  Download,
  FileText,
  RotateCcw,
  ShieldCheck,
  Square,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import type { RenderResult } from './api';

export interface CompareReferenceOption {
  id: string;
  tabLabel: string;
  title: string;
  subtitle: string;
  url: string;
  badgeText: string;
  isHeldoutGroundTruth?: boolean;
}

interface Props {
  result: RenderResult;
  compareOptions?: CompareReferenceOption[];
  onBackTo3D: () => void;
}

interface PanZoomPaneProps {
  src: string;
  alt: string;
  darkCanvas?: boolean;
  emptyText?: string;
}

function PanZoomPane({ src, alt, darkCanvas = false, emptyText }: PanZoomPaneProps) {
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);
  const [dragStart, setDragStart] = useState({ x: 0, y: 0 });
  const [loadErr, setLoadErr] = useState(false);

  useEffect(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setLoadErr(false);
  }, [src]);

  return (
    <div style={{ position: 'relative', flex: 1, overflow: 'hidden', display: 'flex', flexDirection: 'column', background: darkCanvas ? '#121820' : '#1a1a1a' }}>
      {/* Mini floating zoom toolbar */}
      <div
        style={{
          position: 'absolute',
          top: 8,
          right: 8,
          zIndex: 10,
          display: 'flex',
          alignItems: 'center',
          gap: 4,
          background: '#171717',
          border: '1px solid #333333',
          borderRadius: 4,
          padding: '3px 5px',
        }}
      >
        <button
          type="button"
          onClick={() => setZoom((z) => Math.max(0.3, +(z - 0.25).toFixed(2)))}
          style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', padding: '3px 5px', cursor: 'pointer' }}
          title="縮小"
        >
          <ZoomOut size={12} />
        </button>
        <span style={{ fontSize: 10, color: '#a3a3a3', minWidth: 36, textAlign: 'center' }}>{Math.round(zoom * 100)}%</span>
        <button
          type="button"
          onClick={() => setZoom((z) => Math.min(6.0, +(z + 0.25).toFixed(2)))}
          style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', padding: '3px 5px', cursor: 'pointer' }}
          title="放大"
        >
          <ZoomIn size={12} />
        </button>
        <button
          type="button"
          onClick={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}
          style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', padding: '3px 6px', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 3, fontSize: 10 }}
          title="重置視角"
        >
          <RotateCcw size={11} />
          <span>1x</span>
        </button>
      </div>

      <div
        onWheel={(e) => {
          e.preventDefault();
          const delta = e.deltaY < 0 ? 0.18 : -0.18;
          setZoom((z) => Math.min(6.0, Math.max(0.3, +(z + delta).toFixed(2))));
        }}
        onMouseDown={(e) => {
          setDragging(true);
          setDragStart({ x: e.clientX - pan.x, y: e.clientY - pan.y });
        }}
        onMouseMove={(e) => {
          if (!dragging) return;
          setPan({ x: e.clientX - dragStart.x, y: e.clientY - dragStart.y });
        }}
        onMouseUp={() => setDragging(false)}
        onMouseLeave={() => setDragging(false)}
        style={{
          flex: 1,
          overflow: 'hidden',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          cursor: dragging ? 'grabbing' : 'grab',
          userSelect: 'none',
        }}
      >
        {loadErr ? (
          <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 6, color: '#a3a3a3', fontSize: 12, padding: 16 }}>
            <AlertCircle size={18} color="#f59e0b" />
            <span>{emptyText || '無法載入此參考圖面預覽'}</span>
          </div>
        ) : (
          <img
            src={src}
            alt={alt}
            draggable={false}
            onError={() => setLoadErr(true)}
            style={{
              maxWidth: '94%',
              maxHeight: '94%',
              transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
              transformOrigin: 'center center',
              boxShadow: '0 6px 24px rgba(0,0,0,0.45)',
              background: darkCanvas ? '#121820' : '#ffffff',
            }}
          />
        )}
      </div>
    </div>
  );
}

export function DrawingViewport2D({ result, compareOptions = [], onBackTo3D }: Props) {
  const hasCompare = compareOptions.length > 0;
  const [compareMode, setCompareMode] = useState<boolean>(hasCompare);
  const [activeRefId, setActiveRefId] = useState<string>(compareOptions[0]?.id || '');

  useEffect(() => {
    if (compareOptions.length > 0) {
      setCompareMode(true);
      if (!compareOptions.some((o) => o.id === activeRefId)) {
        setActiveRefId(compareOptions[0].id);
      }
    } else {
      setCompareMode(false);
    }
  }, [compareOptions, result.render_id]);

  const activeRef = compareOptions.find((o) => o.id === activeRefId) || compareOptions[0] || null;
  const audit = result.audit;
  const afterSrc = `${result.urls.png}?t=${result.render_id}`;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', width: '100%', height: '100%', background: '#0f0f0f' }}>
      {/* Top Action Bar */}
      <div
        style={{
          height: 44,
          background: '#171717',
          borderBottom: '1px solid #262626',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '0 12px',
          gap: 10,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
          <button
            type="button"
            onClick={onBackTo3D}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '5px 10px',
              background: '#262626',
              border: '1px solid #404040',
              borderRadius: 4,
              color: '#f5f5f5',
              cursor: 'pointer',
              fontSize: 12,
              flexShrink: 0,
            }}
          >
            <ArrowLeft size={14} />
            <span>返回 3D 檢視</span>
          </button>
          <span style={{ fontSize: 12, color: '#a3a3a3', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
            V3 1:1 mm · 比例 <strong style={{ color: '#f5f5f5' }}>{result.paper_scale_label}</strong>
            {result.layout_strategy ? ` · ${result.layout_strategy}` : ''} · 視圖 {result.views.join(' / ')}
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
          {hasCompare && (
            <div style={{ display: 'flex', border: '1px solid #404040', borderRadius: 4, overflow: 'hidden' }}>
              <button
                type="button"
                onClick={() => setCompareMode(true)}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '5px 9px',
                  border: 'none',
                  background: compareMode ? '#2563eb' : '#262626',
                  color: compareMode ? '#ffffff' : '#d4d4d4',
                  cursor: 'pointer',
                  fontSize: 11,
                  fontWeight: 600,
                }}
                title="左右並排對照參考原圖與 V3 出圖"
              >
                <Columns2 size={13} />
                <span>Before / After 對照</span>
              </button>
              <button
                type="button"
                onClick={() => setCompareMode(false)}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '5px 9px',
                  border: 'none',
                  borderLeft: '1px solid #404040',
                  background: !compareMode ? '#2563eb' : '#262626',
                  color: !compareMode ? '#ffffff' : '#d4d4d4',
                  cursor: 'pointer',
                  fontSize: 11,
                  fontWeight: 600,
                }}
                title="單獨放大檢視 V3 工程圖"
              >
                <Square size={12} />
                <span>單圖檢視</span>
              </button>
            </div>
          )}

          <a
            href={result.urls.dxf}
            download
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '5px 10px',
              background: '#2563eb',
              borderRadius: 4,
              color: '#ffffff',
              textDecoration: 'none',
              fontSize: 12,
              fontWeight: 500,
            }}
          >
            <Download size={13} />
            <span>下載 DXF</span>
          </a>
          <a
            href={result.urls.pdf}
            target="_blank"
            rel="noreferrer"
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '5px 10px',
              background: '#262626',
              border: '1px solid #404040',
              borderRadius: 4,
              color: '#e5e5e5',
              textDecoration: 'none',
              fontSize: 12,
            }}
          >
            <FileText size={13} />
            <span>檢視 PDF</span>
          </a>
        </div>
      </div>

      {/* Main Preview Body: Side-by-Side Before/After OR Single After */}
      {compareMode && activeRef ? (
        <div style={{ flex: 1, display: 'flex', overflow: 'hidden', minHeight: 0 }}>
          {/* LEFT PANE: BEFORE (Company Reference OR Held-Out Ground Truth Original) */}
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', borderRight: '1px solid #333333', minWidth: 0 }}>
            <div
              style={{
                background: '#171717',
                borderBottom: '1px solid #262626',
                padding: '6px 10px',
                display: 'flex',
                flexDirection: 'column',
                gap: 4,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                  <span
                    style={{
                      padding: '2px 6px',
                      borderRadius: 3,
                      fontSize: 10,
                      fontWeight: 700,
                      background: activeRef.isHeldoutGroundTruth ? '#b45309' : '#262626',
                      border: activeRef.isHeldoutGroundTruth ? '1px solid #d97706' : '1px solid #404040',
                      color: '#f5f5f5',
                      flexShrink: 0,
                    }}
                  >
                    BEFORE · {activeRef.badgeText}
                  </span>
                  <span style={{ fontSize: 12, fontWeight: 600, color: '#f5f5f5', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {activeRef.title}
                  </span>
                </div>
                {compareOptions.length > 1 && (
                  <div style={{ display: 'flex', gap: 4, flexShrink: 0 }}>
                    {compareOptions.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        onClick={() => setActiveRefId(opt.id)}
                        style={{
                          padding: '2px 7px',
                          borderRadius: 3,
                          fontSize: 10,
                          fontWeight: 600,
                          border: activeRef.id === opt.id ? '1px solid #2563eb' : '1px solid #404040',
                          background: activeRef.id === opt.id ? '#2563eb' : '#262626',
                          color: activeRef.id === opt.id ? '#ffffff' : '#d4d4d4',
                          cursor: 'pointer',
                        }}
                      >
                        {opt.tabLabel}
                      </button>
                    ))}
                  </div>
                )}
              </div>
              <div style={{ fontSize: 11, color: '#a3a3a3', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {activeRef.subtitle}
              </div>
            </div>
            <PanZoomPane
              src={activeRef.url}
              alt={activeRef.title}
              darkCanvas={true}
              emptyText="找不到此參考圖面的向量預覽"
            />
          </div>

          {/* RIGHT PANE: AFTER (V3 Generated Engineering Drawing) */}
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minWidth: 0 }}>
            <div
              style={{
                background: '#171717',
                borderBottom: '1px solid #262626',
                padding: '6px 10px',
                display: 'flex',
                flexDirection: 'column',
                gap: 4,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <span
                    style={{
                      padding: '2px 6px',
                      borderRadius: 3,
                      fontSize: 10,
                      fontWeight: 700,
                      background: '#2563eb',
                      color: '#ffffff',
                    }}
                  >
                    AFTER · V3 自動出圖
                  </span>
                  <span style={{ fontSize: 12, fontWeight: 600, color: '#f5f5f5' }}>
                    {result.part_name}（比例 {result.paper_scale_label}）
                  </span>
                </div>
                <span style={{ display: 'flex', alignItems: 'center', gap: 4, fontSize: 11, color: audit.passed ? '#22c55e' : '#ef4444', fontWeight: 600 }}>
                  <ShieldCheck size={13} />
                  <span>{audit.dimension_count} 標註 · {audit.text_collision_pairs.length}/{audit.leader_text_intersection_count}/{audit.dimensions_inside_body_count}</span>
                </span>
              </div>
              <div style={{ fontSize: 11, color: '#a3a3a3' }}>
                視圖：{result.views.join(' / ')} · 滑鼠滾輪可各自獨立縮放拖曳比對細節
              </div>
            </div>
            <PanZoomPane src={afterSrc} alt="V3 Engineering Drawing" darkCanvas={false} />
          </div>
        </div>
      ) : (
        <PanZoomPane src={afterSrc} alt="V3 Engineering Drawing" darkCanvas={false} />
      )}

      {/* V3 Quality Audit Strip */}
      <div
        style={{
          height: 34,
          background: '#171717',
          borderTop: '1px solid #262626',
          padding: '0 12px',
          display: 'flex',
          alignItems: 'center',
          gap: 14,
          fontSize: 11,
          color: '#d4d4d4',
          overflowX: 'auto',
        }}
      >
        <span style={{ display: 'flex', alignItems: 'center', gap: 4, color: audit.passed ? '#22c55e' : '#ef4444', fontWeight: 600 }}>
          <CheckCircle2 size={13} />
          <span>{audit.passed ? 'V3 品質稽核通過' : '稽核警示'}</span>
        </span>
        <span>1:1 mm: {audit.units_mm ? 'OK' : 'FAIL'}</span>
        <span>標註數: {audit.dimension_count}</span>
        <span>碰撞: {audit.text_collision_pairs.length}</span>
        <span>引線切穿文字: {audit.leader_text_intersection_count}</span>
        <span>輪廓內標註: {audit.dimensions_inside_body_count}</span>
        <span>中心線: {audit.centerline_count}</span>
        <span>真實圓弧: {audit.circle_arc_entity_count}</span>
        <span>DXF Error/Fix: {audit.audit_error_count}/{audit.audit_fix_count}</span>
        {result.archived && (
          <span style={{ color: '#60a5fa' }}>
            已自動歸檔 {result.archived.archived_case_count} 筆個人公差案例
          </span>
        )}
      </div>
    </div>
  );
}
