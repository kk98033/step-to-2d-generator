import { useState } from 'react';
import { ArrowLeft, CheckCircle2, Download, FileText, RotateCcw, ZoomIn, ZoomOut } from 'lucide-react';
import type { RenderResult } from './api';

interface Props {
  result: RenderResult;
  onBackTo3D: () => void;
}

export function DrawingViewport2D({ result, onBackTo3D }: Props) {
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);
  const [dragStart, setDragStart] = useState({ x: 0, y: 0 });

  const audit = result.audit;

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
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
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
            }}
          >
            <ArrowLeft size={14} />
            <span>返回 3D 檢視</span>
          </button>
          <span style={{ fontSize: 12, color: '#a3a3a3' }}>
            V3 1:1 mm 工程圖 · 比例 <strong style={{ color: '#f5f5f5' }}>{result.paper_scale_label}</strong> · 視圖{' '}
            {result.views.join(' / ')}
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <button
            type="button"
            onClick={() => setZoom((z) => Math.max(0.3, +(z - 0.2).toFixed(2)))}
            style={{ background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', padding: '5px 7px', cursor: 'pointer' }}
            title="縮小"
          >
            <ZoomOut size={14} />
          </button>
          <span style={{ fontSize: 11, color: '#a3a3a3', minWidth: 42, textAlign: 'center' }}>{Math.round(zoom * 100)}%</span>
          <button
            type="button"
            onClick={() => setZoom((z) => Math.min(4.5, +(z + 0.2).toFixed(2)))}
            style={{ background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', padding: '5px 7px', cursor: 'pointer' }}
            title="放大"
          >
            <ZoomIn size={14} />
          </button>
          <button
            type="button"
            onClick={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}
            style={{ background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', padding: '5px 8px', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4, fontSize: 11 }}
          >
            <RotateCcw size={12} />
            <span>1x</span>
          </button>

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

      {/* Interactive Pan/Zoom Canvas */}
      <div
        onWheel={(e) => {
          e.preventDefault();
          const delta = e.deltaY < 0 ? 0.15 : -0.15;
          setZoom((z) => Math.min(4.5, Math.max(0.3, +(z + delta).toFixed(2))));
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
          background: '#1a1a1a',
          userSelect: 'none',
        }}
      >
        <img
          src={`${result.urls.png}?t=${result.render_id}`}
          alt="V3 Engineering Drawing"
          draggable={false}
          style={{
            maxWidth: '94%',
            maxHeight: '94%',
            transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
            transformOrigin: 'center center',
            boxShadow: '0 6px 24px rgba(0,0,0,0.45)',
            background: '#ffffff',
          }}
        />
      </div>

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
