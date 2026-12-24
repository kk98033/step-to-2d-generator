import React, { useState, useEffect, useRef, useCallback } from 'react';
import { 
  FileText, File, Folder, FolderOpen, Loader2, CheckCircle, 
  ChevronRight, ChevronDown, AlertTriangle, BookOpen, ArrowLeft, 
  Home, ZoomIn, ZoomOut, CheckSquare, Square, 
  Layers, Sparkles, Wand2, Download, Save, Trash2, RotateCcw, RefreshCw,
  Cpu, Database, ExternalLink, FlaskConical, Activity, Upload, X, UserRound, ShieldCheck,
  Pencil, Check, Eye, Wifi, WifiOff
} from 'lucide-react';
import axios from 'axios';
import { AnalysisCache } from './analysisCache';
import { readWorkspace, saveWorkspace, type WorkspaceLocation } from './workspaceSession';
import './annotationTask.css';
import { annotationDraftKey, readAnnotationDraft, saveAnnotationDraft, draftFromRecords } from './annotationDraft';
import CaseLibraryPanel from './CaseLibraryPanel';
import RecommendationScopePanel from './RecommendationScopePanel';
import { readRecommendationScope, saveRecommendationScope } from './recommendationScopeStorage';
import { AccountDialog, LoginPage, type AuthUser } from './AccountPortal';
import { ForceconMark } from './BrandLogo';
import { KbUploadModal } from './KbUploadModal';
import SystemStatus, {
  DRAWBRIDGE_CONNECTION_EVENT,
  type DrawbridgeConnectionState,
} from './SystemStatus';
import { V3AagWorkbenchPanel } from './V3AagWorkbenchPanel';
import { ModelDiffWorkbench } from './ModelDiffWorkbench';
import { clearV4PanelCache } from './V4NotesAndDerivedPanel';
import {
  fetchV4LabInfo,
  getActiveV3AnalysisJob,
  getActiveV3RenderJob,
  V3_RENDER_QUEUE_EVENT,
  type EngineId,
  type V3RenderJobStatus,
  type V4LabInfoResponse,
} from './v3AagApi';
import { Canvas, useThree } from '@react-three/fiber';
import { OrbitControls, Html } from '@react-three/drei';
import { STLLoader } from 'three/examples/jsm/loaders/STLLoader.js';
import * as THREE from 'three';

const API_BASE = import.meta.env.VITE_API_BASE_URL || '';
const FULL_ASSEMBLY_PART_ID = '__full_assembly__';
const isFullAssemblyPartId = (id?: string | null): boolean =>
  id === '__full_assembly__' || id === '_full_assembly';

const findFirstLeafPartId = (
  tree: any,
  partsMap?: Record<string, any> | null,
): string | null => {
  const dfs = (node: any): string | null => {
    if (!node || typeof node !== 'object') return null;
    const children = Array.isArray(node.children) ? node.children : [];
    if (children.length === 0) {
      if (
        typeof node.file_prefix === 'string' &&
        node.file_prefix &&
        !isFullAssemblyPartId(node.file_prefix)
      ) {
        return node.file_prefix;
      }
      return null;
    }
    for (const child of children) {
      const found = dfs(child);
      if (found) return found;
    }
    return null;
  };
  const leafFromTree = dfs(tree);
  if (leafFromTree) return leafFromTree;
  const nonRootKey = Object.keys(partsMap || {}).find(
    (k) => Boolean(k) && !isFullAssemblyPartId(k),
  );
  if (nonRootKey) return nonRootKey;
  if (typeof tree?.file_prefix === 'string' && tree.file_prefix) {
    return tree.file_prefix;
  }
  const anyKey = Object.keys(partsMap || {})[0];
  return anyKey || null;
};

const pickInitialPartId = (
  tree: any,
  partsMap?: Record<string, any> | null,
): string | null => {
  const distinctPartKeys = Object.keys(partsMap || {}).filter(
    (k) => Boolean(k) && !isFullAssemblyPartId(k),
  );
  if (distinctPartKeys.length > 1) {
    return FULL_ASSEMBLY_PART_ID;
  }
  return findFirstLeafPartId(tree, partsMap);
};
axios.defaults.withCredentials = true;

const formatHistoricalTolerance = (config: Record<string, any> = {}) => {
  const mode = String(config.mode || 'NONE').toUpperCase();
  if (mode === 'FIT') return config.fit_class || 'FIT';
  if (mode === 'CUSTOM_SYMMETRIC') {
    const dev = Math.abs(Number(config.dev ?? config.upper_dev ?? 0));
    return `±${dev.toFixed(3)} mm`;
  }
  if (mode === 'CUSTOM_LIMITS' || mode === 'GROOVE') {
    const upper = Number(config.upper_dev || 0);
    const lower = Number(config.lower_dev || 0);
    return `${upper >= 0 ? '+' : ''}${upper.toFixed(3)} / ${lower >= 0 ? '+' : ''}${lower.toFixed(3)} mm`;
  }
  return '未指定公差';
};

const defaultCandidateRuleIds = (rules: any[], engine: string, limit = 15): string[] => {
  const renderable = rules.filter((rule: any) => {
    const category = String(rule.category || rule.type || '').toLowerCase();
    return rule.render_eligible !== false && !category.includes('fillet') && !category.includes('round');
  });
  if (engine === 'experimental_v026') {
    const hasServerPolicy = renderable.some((rule: any) => typeof rule.default_selected === 'boolean');
    const selected = hasServerPolicy
      ? renderable.filter((rule: any) => rule.default_selected)
      : renderable.filter((rule: any) => String(rule.verification_status || '') === 'AUTO_VERIFIED');
    return selected.slice(0, limit).map((rule: any) => rule.rule_id || rule.id);
  }
  return renderable.slice(0, limit).map((rule: any) => rule.rule_id || rule.id);
};

interface TreeNode {
  name: string;
  type: string;
  children: { [key: string]: TreeNode };
}

// --- Single Part 3D Viewer with 3D Feature Annotations ---
function SinglePartViewerWithFeatures({ 
  stlUrl, 
  featureRecords, 
  selectedFeatureIds, 
  hoveredFeatureId, 
  focusedFeatureId,
  viewMode,
  onHoverFeature, 
  onSelectFeature,
  onModelLoaded,
}: {
  stlUrl: string;
  featureRecords: any[];
  selectedFeatureIds: Set<string>;
  hoveredFeatureId: string | null;
  focusedFeatureId?: string | null;
  viewMode?: { type: string; ts: number } | null;
  onHoverFeature: (id: string | null) => void;
  onSelectFeature: (id: string) => void;
  onModelLoaded?: (radius: number) => void;
}) {
  const [geometry, setGeometry] = useState<THREE.BufferGeometry | null>(null);
  const [modelCenter, setModelCenter] = useState<THREE.Vector3>(new THREE.Vector3(0, 0, 0));
  const [modelRadius, setModelRadius] = useState<number>(20);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const { camera, controls } = useThree();

  const applyView = (type: string, radius: number) => {
    const r = Math.max(1.0, radius);
    const dist = r * 2.2;
    const target = new THREE.Vector3(0, 0, 0);

    if (type === 'front') {
      camera.position.set(0, 0, dist * 1.5);
    } else if (type === 'top') {
      camera.position.set(0, dist * 1.5, 0.0001);
    } else if (type === 'right') {
      camera.position.set(dist * 1.5, 0, 0);
    } else if (type === 'iso' || type === 'fit') {
      camera.position.set(dist, dist * 0.75, dist);
    }

    (camera as THREE.PerspectiveCamera).near = Math.max(0.001, r * 0.01);
    (camera as THREE.PerspectiveCamera).far = Math.max(1000, r * 200);
    camera.lookAt(target);
    camera.updateProjectionMatrix();

    if (controls) {
      (controls as any).target.copy(target);
      (controls as any).update();
    }
  };

  useEffect(() => {
    if (!stlUrl) return;
    setLoading(true);
    setError(null);
    setGeometry(null);

    const loader = new STLLoader();
    loader.load(
      stlUrl,
      (geom: any) => {
        geom.computeVertexNormals();
        geom.computeBoundingBox();
        geom.computeBoundingSphere();

        const center = new THREE.Vector3();
        geom.boundingBox!.getCenter(center);
        setModelCenter(center.clone());
        geom.translate(-center.x, -center.y, -center.z);

        const sphere = geom.boundingSphere!;
        const radius = Math.max(1.0, sphere.radius);
        setModelRadius(radius);
        if (onModelLoaded) onModelLoaded(radius);

        applyView('iso', radius);

        setGeometry(geom);
        setLoading(false);
      },
      undefined,
      (err: any) => {
        console.error('STL load error:', err);
        setError('無法載入 3D 模型');
        setLoading(false);
      }
    );

    return () => {
      if (geometry) geometry.dispose();
    };
  }, [stlUrl]);

  useEffect(() => {
    if (viewMode && modelRadius && geometry) {
      applyView(viewMode.type, modelRadius);
    }
  }, [viewMode]);

  if (loading) {
    return (
      <Html center>
        <div style={{ minWidth: 210, padding: '12px 16px', borderRadius: 6, border: '1px solid #404040', background: '#171717', color: '#e5e5e5', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 9, fontSize: 12, boxShadow: '0 8px 24px rgba(0,0,0,0.45)' }}>
          <Loader2 size={17} color="#3b82f6" className="animate-spin" />
          <span>正在載入 3D 模型…</span>
        </div>
      </Html>
    );
  }
  if (error || !geometry) {
    return (
      <Html center>
        <div style={{ minWidth: 210, padding: '12px 16px', borderRadius: 6, border: '1px solid #7f1d1d', background: '#171717', color: '#fca5a5', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 9, fontSize: 12 }}>
          <AlertTriangle size={17} />
          <span>{error || '3D 模型無法顯示'}</span>
        </div>
      </Html>
    );
  }

  return (
    <group>
      {/* 3D Model Mesh */}
      <mesh geometry={geometry}>
        <meshPhongMaterial
          color="#38bdf8"
          emissive="#082f49"
          specular="#bae6fd"
          shininess={60}
          flatShading={false}
          side={THREE.DoubleSide}
          transparent={true}
          opacity={0.88}
        />
      </mesh>

      {/* Wireframe Substructure */}
      <mesh geometry={geometry}>
        <meshBasicMaterial
          color="#0284c7"
          wireframe={true}
          transparent={true}
          opacity={0.15}
        />
      </mesh>

      {/* 3D Features Pins & Annotations & 3D Bounding Boxes */}
      {featureRecords.map((feat, idx) => {
        const featureId = feat.id || feat.rule_id;
        const isHovered = hoveredFeatureId === featureId || focusedFeatureId === featureId;
        if (!selectedFeatureIds.has(featureId) && !isHovered) return null;

        const tag = featureId || `F${idx + 1}`;
        const fType = (feat.type || feat.canonical_feature_type || feat.category || feat.feature_family || '').toLowerCase();
        let tagBg = '#0284c7';
        if (fType.includes('journal') || fType.includes('shaft')) tagBg = '#2563eb';
        else if (fType.includes('groove') || fType.includes('slot')) tagBg = '#9333ea';
        else if (fType.includes('cone') || fType.includes('chamfer')) tagBg = '#d97706';
        else if (fType.includes('step')) tagBg = '#ea580c';
        else if (fType.includes('fillet')) tagBg = '#db2777';
        else if (fType.includes('hole')) tagBg = '#059669';
        else if (fType.includes('datum')) tagBg = '#4f46e5';
        const boxColor = isHovered ? '#fbbf24' : tagBg;

        const displayGeometry = feat.display_geometry || {};
        if (displayGeometry.kind === 'point_set' && Array.isArray(displayGeometry.points)) {
          const points = displayGeometry.points.filter((point: any) => Array.isArray(point) && point.length >= 3);
          const radius = Math.max(Number(displayGeometry.radius) || 0, modelRadius * 0.006);
          return <group key={featureId || idx}>
            {points.map((point: number[], pointIndex: number) => (
              <mesh
                key={`${featureId}-${pointIndex}`}
                position={[point[0] - modelCenter.x, point[1] - modelCenter.y, point[2] - modelCenter.z]}
                onPointerOver={(event) => { event.stopPropagation(); onHoverFeature(featureId); }}
                onPointerOut={(event) => { event.stopPropagation(); onHoverFeature(null); }}
                onClick={(event) => { event.stopPropagation(); onSelectFeature(featureId); }}
              >
                <sphereGeometry args={[radius * (isHovered ? 1.25 : 1), 18, 18]} />
                <meshStandardMaterial color={boxColor} emissive={boxColor} emissiveIntensity={isHovered ? 1.2 : 0.35} transparent opacity={isHovered ? 0.7 : 0.25} depthWrite={false} />
              </mesh>
            ))}
          </group>;
        }
        if (
          displayGeometry.kind === 'linear_span'
          && Array.isArray(displayGeometry.start)
          && Array.isArray(displayGeometry.end)
          && displayGeometry.start.length >= 3
          && displayGeometry.end.length >= 3
        ) {
          const start = new THREE.Vector3(...displayGeometry.start.slice(0, 3)).sub(modelCenter);
          const end = new THREE.Vector3(...displayGeometry.end.slice(0, 3)).sub(modelCenter);
          const direction = end.clone().sub(start);
          const length = direction.length();
          if (!Number.isFinite(length) || length <= 1e-6) return null;
          const midpoint = start.clone().add(end).multiplyScalar(0.5);
          const rotation = new THREE.Quaternion().setFromUnitVectors(
            new THREE.Vector3(0, 1, 0), direction.clone().normalize(),
          );
          const radius = Math.max(Number(displayGeometry.radius) || 0, modelRadius * 0.004);
          return <group key={featureId || idx} position={midpoint} quaternion={rotation}>
            <mesh
              onPointerOver={(event) => { event.stopPropagation(); onHoverFeature(featureId); }}
              onPointerOut={(event) => { event.stopPropagation(); onHoverFeature(null); }}
              onClick={(event) => { event.stopPropagation(); onSelectFeature(featureId); }}
            >
              <cylinderGeometry args={[radius, radius, length, 18]} />
              <meshStandardMaterial color={boxColor} emissive={boxColor} emissiveIntensity={isHovered ? 1.2 : 0.2} transparent opacity={isHovered ? 0.55 : 0.14} depthWrite={false} />
            </mesh>
            <mesh><cylinderGeometry args={[radius * 1.08, radius * 1.08, length, 18]} /><meshBasicMaterial color={boxColor} wireframe transparent opacity={isHovered ? 1 : 0.75} depthTest={!isHovered} /></mesh>
            {(isHovered || selectedFeatureIds.size <= 8) && <Html position={[0, length / 2 + radius * 2, 0]} center distanceFactor={22} style={{ pointerEvents: 'auto', cursor: 'pointer', userSelect: 'none', zIndex: isHovered ? 99 : 1 }}>
              <div onMouseEnter={() => onHoverFeature(featureId)} onMouseLeave={() => onHoverFeature(null)} onClick={() => onSelectFeature(featureId)} style={{ background: '#0f172a', border: `1px solid ${boxColor}`, color: '#e5e7eb', padding: '4px 7px', fontSize: 10, whiteSpace: 'nowrap' }}>{tag} · {feat.name || feat.label || feat.measurement_role || ''}</div>
            </Html>}
          </group>;
        }

        const geom = feat.geometry || {};
        let rawPos: [number, number, number] | null = null;
        let rawSize: [number, number, number] = [2.0, 1.5, 2.0];

        if (Array.isArray(geom.center) && geom.center.length >= 3) {
          rawPos = [geom.center[0], geom.center[1], geom.center[2]];
        } else if (Array.isArray(geom.point) && geom.point.length >= 3) {
          rawPos = [geom.point[0], geom.point[1], geom.point[2]];
        } else if (geom.kind === 'cone' && Array.isArray(geom.center)) {
          rawPos = [geom.center[0], geom.center[1], geom.center[2]];
        } else if (geom.kind === 'fillet' && Array.isArray(geom.mid_point)) {
          rawPos = [geom.mid_point[0], geom.mid_point[1], geom.mid_point[2]];
        } else if (typeof geom.position === 'number') {
          // Axis position along Y
          rawPos = [0, geom.position, 0];
        }

        if (Array.isArray(geom.size) && geom.size.length >= 3) {
          rawSize = [
            Math.max(0.3, Number(geom.size[0]) || 2.0),
            Math.max(0.2, Number(geom.size[1]) || 1.5),
            Math.max(0.3, Number(geom.size[2]) || 2.0),
          ];
        } else if (typeof geom.diameter === 'number') {
          const d = geom.diameter;
          const l = geom.length || geom.width || geom.height || 1.0;
          rawSize = [d, Math.max(0.3, l), d];
        } else if (geom.size && typeof geom.size === 'object') {
          rawSize = [
            Math.max(0.3, geom.size.W || 2.0),
            Math.max(0.2, geom.size.H || 2.0),
            Math.max(0.3, geom.size.D || 2.0),
          ];
        }

        if (!rawPos) return null;

        const pos: [number, number, number] = [
          rawPos[0] - modelCenter.x,
          rawPos[1] - modelCenter.y,
          rawPos[2] - modelCenter.z,
        ];

        return (
          <group key={featureId || idx} position={pos}>
            {isHovered && (
              <mesh scale={[1.2, 1.2, 1.2]}>
                <boxGeometry args={[rawSize[0] * 1.08, rawSize[1] * 1.04, rawSize[2] * 1.08]} />
                <meshBasicMaterial color="#fde047" wireframe transparent opacity={0.95} depthTest={false} />
              </mesh>
            )}
            {/* 3D Wireframe Bounding Box (3D 框框) */}
            <mesh
              onPointerOver={(e) => { e.stopPropagation(); onHoverFeature(featureId); }}
              onPointerOut={(e) => { e.stopPropagation(); onHoverFeature(null); }}
              onClick={(e) => { e.stopPropagation(); onSelectFeature(featureId); }}
            >
              <boxGeometry args={[rawSize[0] * (isHovered ? 1.14 : 1.08), rawSize[1] * (isHovered ? 1.1 : 1.04), rawSize[2] * (isHovered ? 1.14 : 1.08)]} />
              <meshBasicMaterial
                color={boxColor}
                wireframe={true}
                transparent={true}
                opacity={isHovered ? 1.0 : 0.75}
                depthTest={!isHovered}
              />
            </mesh>

            {/* 3D Semi-Transparent Shaded Volumetric Zone */}
            <mesh
              onPointerOver={(e) => { e.stopPropagation(); onHoverFeature(featureId); }}
              onPointerOut={(e) => { e.stopPropagation(); onHoverFeature(null); }}
              onClick={(e) => { e.stopPropagation(); onSelectFeature(featureId); }}
            >
              <boxGeometry args={[rawSize[0], rawSize[1], rawSize[2]]} />
              <meshStandardMaterial
                color={boxColor}
                emissive={boxColor}
                emissiveIntensity={isHovered ? 1.6 : 0.15}
                transparent={true}
                opacity={isHovered ? 0.72 : 0.08}
                roughness={0.2}
                depthWrite={false}
                depthTest={!isHovered}
              />
            </mesh>

            {/* Glowing 3D Center Marker Pin */}
            <mesh position={[0, rawSize[1] / 2 + 0.1, 0]}>
              <sphereGeometry args={[isHovered ? 0.25 : 0.12, 16, 16]} />
              <meshStandardMaterial
                color={boxColor}
                emissive={boxColor}
                emissiveIntensity={isHovered ? 1.8 : 0.6}
                roughness={0.2}
              />
            </mesh>

            {/* 3D Floating HTML Label Pin (僅在 Hover、聚焦或特徵數量 <= 8 時渲染，避免畫面過度遮擋) */}
            {(isHovered || selectedFeatureIds.size <= 8) && (
              <Html
                position={[0, rawSize[1] / 2 + 0.5, 0]}
                center
                distanceFactor={22}
                style={{
                  pointerEvents: 'auto',
                  cursor: 'pointer',
                  userSelect: 'none',
                  transition: 'all 0.15s ease',
                  transform: isHovered ? 'scale(1.18)' : 'scale(1.0)',
                  zIndex: isHovered ? 99 : 1,
                }}
              >
                <div
                  onMouseEnter={() => onHoverFeature(featureId)}
                  onMouseLeave={() => onHoverFeature(null)}
                  onClick={() => onSelectFeature(featureId)}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 5,
                    background: isHovered ? 'rgba(15, 23, 42, 0.98)' : 'rgba(15, 23, 42, 0.88)',
                    border: `1.5px solid ${boxColor}`,
                    borderRadius: 6,
                    padding: '3px 8px',
                    color: '#fff',
                    fontSize: 11,
                    fontWeight: 600,
                    whiteSpace: 'nowrap',
                    boxShadow: isHovered ? '0 0 18px rgba(251, 191, 36, 0.7)' : '0 2px 8px rgba(0,0,0,0.5)',
                    backdropFilter: 'blur(4px)',
                  }}
                >
                  <span
                    style={{
                      fontSize: 9,
                      padding: '1px 5px',
                      borderRadius: 3,
                      background: boxColor,
                      color: isHovered ? '#000' : '#fff',
                      fontWeight: 700,
                    }}
                  >
                    {tag}
                  </span>
                  <span>{feat.name}</span>
                </div>
              </Html>
            )}
          </group>
        );
      })}
    </group>
  );
}

// --- Single Part 3D Viewer (loads one STL at a time, imperatively) ---
function SinglePartViewer({ stlUrl }: { stlUrl: string }) {
  const [geometry, setGeometry] = useState<THREE.BufferGeometry | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const { camera } = useThree();

  useEffect(() => {
    if (!stlUrl) return;
    setLoading(true);
    setError(null);
    setGeometry(null);

    const loader = new STLLoader();
    loader.load(
      stlUrl,
      (geom: any) => {
        // Recompute normals to avoid NaN issues from ASCII STL
        geom.computeVertexNormals();
        geom.computeBoundingBox();
        geom.computeBoundingSphere();

        // Auto-center the geometry
        const center = new THREE.Vector3();
        geom.boundingBox!.getCenter(center);
        geom.translate(-center.x, -center.y, -center.z);

        // Auto-fit camera
        const sphere = geom.boundingSphere!;
        const radius = sphere.radius;
        const dist = radius * 3;
        (camera as THREE.PerspectiveCamera).position.set(dist, dist, dist);
        (camera as THREE.PerspectiveCamera).near = 0.01;
        (camera as THREE.PerspectiveCamera).far = radius * 100;
        (camera as THREE.PerspectiveCamera).updateProjectionMatrix();

        setGeometry(geom);
        setLoading(false);
      },
      undefined,
      (err: any) => {
        console.error('STL load error:', err);
        setError('無法載入 3D 模型');
        setLoading(false);
      }
    );

    return () => {
      // cleanup old geometry
      if (geometry) geometry.dispose();
    };
  }, [stlUrl]);

  if (loading) return null;
  if (error || !geometry) return null;

  return (
    <mesh geometry={geometry}>
      <meshPhongMaterial
        color="#94a3b8"
        emissive="#0a0a1a"
        specular="#333333"
        shininess={40}
        flatShading={true}
        side={THREE.DoubleSide}
      />
    </mesh>
  );
}

// --- Tree Component ---
function TreeNode({ node, onSelect, selectedPart, disabled = false }: any) {
  const [expanded, setExpanded] = useState(true);
  const isLeaf = !node.children || node.children.length === 0;
  const isSelected =
    selectedPart === node.file_prefix ||
    (isFullAssemblyPartId(selectedPart) && isFullAssemblyPartId(node.file_prefix));

  // diff colors
  let diffColor = '#aaa';
  let bgColor = 'transparent';
  if (node.diffStatus === 'added') {
    diffColor = '#22c55e';
    bgColor = 'rgba(34, 197, 94, 0.15)';
  } else if (node.diffStatus === 'removed') {
    diffColor = '#ef4444';
    bgColor = 'rgba(239, 68, 68, 0.15)';
  }

  return (
    <div style={{ paddingLeft: 16 }}>
      <div
        onClick={(e) => {
          e.stopPropagation();
          if (disabled) return;
          if (!isLeaf) setExpanded(!expanded);
          if (node.file_prefix) onSelect(node.file_prefix);
        }}
        style={{
          display: 'flex',
          alignItems: 'center',
          padding: '4px 8px',
          cursor: disabled ? 'not-allowed' : 'pointer',
          opacity: disabled && !isSelected ? 0.65 : 1,
          borderRadius: 4,
          fontSize: 13,
          background: isSelected ? '#3B82F6' : bgColor,
          color: isSelected ? '#fff' : diffColor,
          border: node.diffStatus && node.diffStatus !== 'unchanged' ? `1px solid ${diffColor}55` : '1px solid transparent',
          marginBottom: 2,
          minWidth: 0
        }}
        onMouseEnter={(e) => { if (!isSelected && !disabled) (e.currentTarget as HTMLDivElement).style.background = node.diffStatus && node.diffStatus !== 'unchanged' ? bgColor : '#1a1a1a'; }}
        onMouseLeave={(e) => { if (!isSelected) (e.currentTarget as HTMLDivElement).style.background = bgColor; }}
      >
        <div style={{ flexShrink: 0, display: 'flex', alignItems: 'center' }}>
          {!isLeaf ? (expanded ? <ChevronDown size={14} style={{ marginRight: 4 }} /> : <ChevronRight size={14} style={{ marginRight: 4 }} />) : <span style={{ width: 18 }} />}
          {!isLeaf ? (expanded ? <FolderOpen size={16} style={{ marginRight: 8, color: '#eab308' }} /> : <Folder size={16} style={{ marginRight: 8, color: '#eab308' }} />) : <FileText size={16} style={{ marginRight: 8, color: '#60a5fa' }} />}
        </div>
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', flex: 1 }}>{node.name}</span>
      </div>
      {expanded && !isLeaf && (
        <div>
          {node.children.map((child: any, idx: number) => (
            <TreeNode key={idx} node={child} onSelect={onSelect} selectedPart={selectedPart} disabled={disabled} />
          ))}
        </div>
      )}
    </div>
  );
}

// --- Example Tree Node ---
function ExampleTreeNode({ node, onSelect, selectedExample }: any) {
  const [expanded, setExpanded] = useState(
    node.name === '業主範例圖 (Reference)' ||
    node.name === 'FAN 20260625 已處理工程圖'
  );
  const isLeaf = node.type === 'file';
  const isSelected = selectedExample?.url === node.url;

  return (
    <div style={{ paddingLeft: node.name === '業主範例圖 (Reference)' ? 0 : 16 }}>
      <div
        onClick={(e) => {
          e.stopPropagation();
          if (!isLeaf) setExpanded(!expanded);
          else onSelect(node);
        }}
        style={{
          display: 'flex',
          alignItems: 'center',
          padding: '6px 8px',
          cursor: 'pointer',
          borderRadius: 6,
          fontSize: 13,
          background: isSelected ? '#3B82F6' : 'transparent',
          color: isSelected ? '#fff' : '#ccc',
          marginBottom: 2
        }}
        onMouseEnter={(e) => { if (!isSelected) (e.currentTarget as HTMLDivElement).style.background = '#1a1a1a'; }}
        onMouseLeave={(e) => { if (!isSelected) (e.currentTarget as HTMLDivElement).style.background = 'transparent'; }}
      >
        {!isLeaf ? (expanded ? <ChevronDown size={14} style={{ marginRight: 4 }} /> : <ChevronRight size={14} style={{ marginRight: 4 }} />) : <span style={{ width: 18 }} />}
        {!isLeaf ? (expanded ? <FolderOpen size={16} style={{ marginRight: 8, color: '#eab308' }} /> : <Folder size={16} style={{ marginRight: 8, color: '#eab308' }} />) : <FileText size={16} style={{ marginRight: 8, color: '#a78bfa' }} />}
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{node.display_name || node.name}</span>
      </div>
      {expanded && !isLeaf && node.children && (
        <div>
          {node.children.map((child: any, idx: number) => (
            <ExampleTreeNode key={idx} node={child} onSelect={onSelect} selectedExample={selectedExample} />
          ))}
        </div>
      )}
    </div>
  );
}

// --- Main App ---
function WorkspaceApp({
  user,
  onWorkspaceStatusChange,
}: {
  user: AuthUser;
  onWorkspaceStatusChange?: (effectiveStatus: string) => void;
}) {
  const [uploadMode, setUploadMode] = useState<'single' | 'diff'>('single');
  
  const [file, setFile] = useState<globalThis.File | null>(null);
  const [uploadDisplayName, setUploadDisplayName] = useState<string>('');
  const [duplicateUploadModal, setDuplicateUploadModal] = useState<{
    existing: { id: string; name: string; source_filename?: string; created_at?: string };
    message: string;
  } | null>(null);
  const [editingModelId, setEditingModelId] = useState<string | null>(null);
  const [editingModelName, setEditingModelName] = useState<string>('');
  const [modelActionBusyId, setModelActionBusyId] = useState<string | null>(null);
  const [modelActionError, setModelActionError] = useState<string | null>(null);
  const [thumbBrokenIds, setThumbBrokenIds] = useState<Record<string, boolean>>({});
  const [previewThumbModal, setPreviewThumbModal] = useState<{ name: string; url: string } | null>(null);
  const [deleteModelModal, setDeleteModelModal] = useState<{
    model: { id: string; name: string };
    loadingImpact: boolean;
    impact: {
      personal_snapshots: number;
      company_snapshots: number;
      personal_cases: number;
      render_history: number;
      legacy_artifacts: number;
      total_ref_records: number;
      has_db_records: boolean;
      can_delete_company_db: boolean;
    } | null;
    deleteDbRecords: boolean;
    includeCompanyDb: boolean;
    deleting: boolean;
  } | null>(null);
  const [fileOld, setFileOld] = useState<globalThis.File | null>(null);
  const [fileNew, setFileNew] = useState<globalThis.File | null>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [progressMsg, setProgressMsg] = useState("");
  const [logs, setLogs] = useState<string[]>([]);
  const [progress, setProgress] = useState({ current: 0, total: 0 });
  const [queuePosition, setQueuePosition] = useState(0);
  const [analysisWorkerLimit, setAnalysisWorkerLimit] = useState(1);
  const [activeJobFilename, setActiveJobFilename] = useState('');

  const [results, setResults] = useState<any>(null);
  const [selectedPart, setSelectedPart] = useState<string | null>(null);
  const [existingModels, setExistingModels] = useState<any[]>([]);
  const [exampleTree, setExampleTree] = useState<any>(null);
  const [processedTree, setProcessedTree] = useState<any>(null);
  const [selectedExample, setSelectedExample] = useState<any>(null);
  const [viewerTitle, setViewerTitle] = useState('公司範例圖');
  const [zoom, setZoom] = useState(1);
  const [showFeatureLayer, setShowFeatureLayer] = useState(false);
  const [featureRecords, setFeatureRecords] = useState<any[]>([]);
  const [selectedFeatureIds, setSelectedFeatureIds] = useState<Set<string>>(new Set());
  const [hoveredFeatureId, setHoveredFeatureId] = useState<string | null>(null);
  const [focusedFeatureId, setFocusedFeatureId] = useState<string | null>(null);
  const [featureFilter, setFeatureFilter] = useState<string>('ALL');
  const [featureSearch, setFeatureSearch] = useState<string>('');
  const [feature3DViewMode, setFeature3DViewMode] = useState<{ type: string; ts: number } | null>(null);
  const [feature3DModelRadius, setFeature3DModelRadius] = useState<number>(20);

  // --- Smart Annotation Studio State ---
  const [viewTab, setViewTab] = useState<'main' | 'features3d' | 'smart_annotation'>('smart_annotation');
  const [isV3PartBusy, setIsV3PartBusy] = useState<boolean>(false);
  const [v3BusyLabel, setV3BusyLabel] = useState<string>('');
  const handleV3BusyStateChange = useCallback((busy: boolean, label?: string) => {
    setIsV3PartBusy(busy);
    setV3BusyLabel(busy ? (label || '解析與繪圖中，暫時鎖定切換...') : '');
  }, []);
  const resetToHome = useCallback(() => {
    setStatus('idle');
    setFile(null);
    setFileOld(null);
    setFileNew(null);
    setSelectedPart(null);
    setResults(null);
    setJobId(null);
    setIsV3PartBusy(false);
    setV3BusyLabel('');
    setCustomDrawingResult(null);
    setSelectedExample(null);
    setZoom(1);
    setShowFeatureLayer(false);
  }, []);
  const [annotationTemplates, setAnnotationTemplates] = useState<any[]>([]);
  const [selectedTemplateId, setSelectedTemplateId] = useState<string>('shaft_standard_preset');
  const [candidateEngine, setCandidateEngine] = useState<EngineId>('v3_aag');
  const [candidateEngineMeta, setCandidateEngineMeta] = useState<any>(null);
  const [includeHalfSection, setIncludeHalfSection] = useState(false);
  const [candidateRules, setCandidateRules] = useState<any[]>([]);
  const [selectedRuleIds, setSelectedRuleIds] = useState<Set<string>>(new Set());
  const [expandedRuleIds, setExpandedRuleIds] = useState<Set<string>>(new Set());
  const [collapsedControllerSections, setCollapsedControllerSections] = useState<Set<string>>(new Set(['templates']));
  const ruleCardRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const [ruleConfig, setRuleConfig] = useState<Record<string, {
    enabled?: boolean;
    preferred_view?: string;
    views?: string[];
    target_views?: string[];
    tolerance?: string;
    side?: string;
    sides?: string[];
    baseline?: string;
    offset?: number;
    prefix?: string;
    tolerance_config?: Record<string, any>;
    tolerance_source?: 'HISTORICAL_RAG' | 'ENGINEER_PERSONAL' | 'EXTERNAL_NEURAL_MODEL' | 'MANUAL';
    external_prediction_metadata?: Record<string, any>;
  }>>({});
  const [ruleFilter, setRuleFilter] = useState<string>('ALL');
  const [ruleSearch, setRuleSearch] = useState<string>('');
  const [customDrawingResult, setCustomDrawingResult] = useState<{
    dxf_url?: string;
    pdf_url?: string;
    svg_url?: string;
    png_url?: string;
    timestamp?: string;
    operation_id?: string;
    artifact_id?: string;
    annotation_settings?: any[];
    candidate_engine?: string;
    primary_view?: string;
    report_url?: string;
    multiview_files?: Record<string, any>;
    multiview_layout?: {
      paper?: string;
      scale_text?: string;
      overlap_free?: boolean;
      view_fill_ratio?: number;
    };
    half_section_file?: Record<string, string> | null;
  } | null>(null);
  const [isRenderingDrawing, setIsRenderingDrawing] = useState(false);
  const [annotationJobId, setAnnotationJobId] = useState<string | null>(null);
  const [annotationJobMessage, setAnnotationJobMessage] = useState('');
  const [annotationQueuePosition, setAnnotationQueuePosition] = useState(0);
  const [annotationWorkerLimit, setAnnotationWorkerLimit] = useState(1);
  const [v3QueueJob, setV3QueueJob] = useState<V3RenderJobStatus | null>(null);
  const [kbUploadOpen, setKbUploadOpen] = useState(false);

  useEffect(() => {
    const onQueueUpdate = (evt: Event) => {
      const detail = (evt as CustomEvent<V3RenderJobStatus | null>).detail ?? null;
      setV3QueueJob(detail);
    };
    window.addEventListener(V3_RENDER_QUEUE_EVENT, onQueueUpdate);
    // Initial check on mount (F5 refresh mid-queue recovery)
    Promise.all([
      getActiveV3RenderJob().catch(() => ({ active: false, job: null })),
      getActiveV3AnalysisJob().catch(() => ({ active: false, job: null })),
    ])
      .then(([rRes, aRes]) => {
        const activeJob = (rRes.active && rRes.job) ? rRes.job : ((aRes.active && aRes.job) ? aRes.job : null);
        if (activeJob) {
          setV3QueueJob(activeJob);
        }
      })
      .catch(() => {});
    return () => {
      window.removeEventListener(V3_RENDER_QUEUE_EVENT, onQueueUpdate);
    };
  }, []);

  // Keep polling server-side active V3 jobs whenever v3QueueJob is in an active state
  // (critical when the engineer clicks "返回首頁" mid-analysis: V3AagWorkbenchPanel unmounts
  // and stops its own poller, so App.tsx tracks completion & clears the bottom-right widget cleanly!)
  const isV3QueueJobInFlight = Boolean(
    v3QueueJob && ['queued', 'processing', 'finalizing'].includes(v3QueueJob.status),
  );
  useEffect(() => {
    if (!isV3QueueJobInFlight) return;
    let cancelled = false;
    let pollTimer: number | null = null;
    const pollActive = () => {
      let rFailed = false;
      let aFailed = false;
      Promise.all([
        getActiveV3RenderJob().catch(() => {
          rFailed = true;
          return { active: false, job: null };
        }),
        getActiveV3AnalysisJob().catch(() => {
          aFailed = true;
          return { active: false, job: null };
        }),
      ])
        .then(([nr, na]) => {
          if (cancelled) return;
          const nextJob = (nr.active && nr.job) ? nr.job : ((na.active && na.job) ? na.job : null);
          if (nextJob) {
            setV3QueueJob(nextJob);
            pollTimer = window.setTimeout(pollActive, 1100);
          } else if (rFailed || aFailed) {
            // Transient network error while checking active jobs: keep polling instead of clearing/marking completed
            pollTimer = window.setTimeout(pollActive, 2000);
          } else {
            // Backend job finished (or was cancelled) — release lock & clear stuck widget cleanly
            setV3QueueJob((prev) =>
              prev && ['queued', 'processing', 'finalizing'].includes(prev.status)
                ? { ...prev, status: 'completed', progress: 1, message: '背景階段已完成' }
                : prev,
            );
          }
        })
        .catch(() => {
          if (!cancelled) pollTimer = window.setTimeout(pollActive, 2000);
        });
    };
    pollTimer = window.setTimeout(pollActive, 1200);
    return () => {
      cancelled = true;
      if (pollTimer !== null) window.clearTimeout(pollTimer);
    };
  }, [isV3QueueJobInFlight]);

  // Auto-dismiss ONLY "completed" bottom-right queue badge after 3.5s; keep "error" visible until manually dismissed
  const v3QueueCompletedKey =
    v3QueueJob && v3QueueJob.status === 'completed'
      ? `${v3QueueJob.job_id}:completed`
      : null;
  useEffect(() => {
    if (!v3QueueCompletedKey) return;
    const t = window.setTimeout(() => {
      setV3QueueJob((prev) =>
        prev && prev.status === 'completed' && `${prev.job_id}:completed` === v3QueueCompletedKey
          ? null
          : prev,
      );
    }, 3500);
    return () => window.clearTimeout(t);
  }, [v3QueueCompletedKey]);

  const isAnyV3RenderLocked = Boolean(
    isV3PartBusy ||
      (v3QueueJob && ['queued', 'processing', 'finalizing'].includes(v3QueueJob.status)),
  );

  useEffect(() => {
    if (user.role !== 'ADMIN' && candidateEngine !== 'v3_aag') {
      setCandidateEngine('v3_aag');
      setIncludeHalfSection(false);
      setSelectedRuleIds(new Set());
      setCustomDrawingResult(null);
    }
  }, [user.role, candidateEngine]);
  const [saveTemplateModalOpen, setSaveTemplateModalOpen] = useState(false);
  const [newTemplateName, setNewTemplateName] = useState('');
  const [newTemplateDesc, setNewTemplateDesc] = useState('');
  const [annotationZoom, setAnnotationZoom] = useState(1);
  const [drawingPan, setDrawingPan] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [isPanningDrawing, setIsPanningDrawing] = useState(false);
  const [panStart, setPanStart] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [isLoadingFeatures, setIsLoadingFeatures] = useState<boolean>(false);
  const [isLoadingCandidateRules, setIsLoadingCandidateRules] = useState<boolean>(false);
  const [isReanalyzingPart, setIsReanalyzingPart] = useState<boolean>(false);
  const [isSubmittingModelReanalysis, setIsSubmittingModelReanalysis] = useState<boolean>(false);
  const [analysisLoadError, setAnalysisLoadError] = useState<string | null>(null);
  const [analysisRefreshToken, setAnalysisRefreshToken] = useState(0);
  const forceReanalysisRef = useRef(false);
  const analysisCacheRef = useRef(new AnalysisCache());
  const loadedDraftKeyRef = useRef<string | null>(null);
  const draftEditRevisionRef = useRef(0);
  const currentRulesRef = useRef<any[]>([]);
  currentRulesRef.current = candidateRules;
  const restoreDrawingDraft = (records: any[], modelId: string, partId: string, engine: string) => {
    const key = annotationDraftKey(user.id, modelId, partId, engine);
    const draft = draftFromRecords(records);
    saveAnnotationDraft(window.sessionStorage, key, draft);
    if (loadedDraftKeyRef.current === key) {
      const ids = new Set(currentRulesRef.current.map(rule => rule.rule_id || rule.id));
      setSelectedRuleIds(new Set(draft.selectedIds.filter(id => ids.has(id))));
      setRuleConfig(previous => Object.fromEntries([...ids].map(id => [id, { ...(previous[id] || {}), ...(draft.config[id] || {}) }])));
    }
  };
  useEffect(() => {
    const modelId = results?.model_id || results?.output_dir || jobId;
    if (!modelId || !selectedPart) return;
    const key = annotationDraftKey(user.id, modelId, selectedPart, candidateEngine);
    if (loadedDraftKeyRef.current === key && candidateRules.length) {
      saveAnnotationDraft(window.sessionStorage, key, { selectedIds: [...selectedRuleIds], config: ruleConfig });
    }
  }, [user.id, results?.model_id, results?.output_dir, jobId, selectedPart, candidateEngine, selectedRuleIds, ruleConfig, candidateRules]);
  const restoredDrawingRef = useRef<{ partId: string | null; drawing: any } | null>(null);
  const [workspaceRestored, setWorkspaceRestored] = useState(false);
  const [annotationTask, setAnnotationTask] = useState<any>(null);
  const [isOpeningAnnotationResult, setIsOpeningAnnotationResult] = useState(false);
  const [drawingHistory, setDrawingHistory] = useState<any[]>([]);
  const shownCompletionRef = useRef<string | null>(null);
  const drawingContextRef = useRef<any>(null);
  drawingContextRef.current = { modelId: results?.model_id || results?.output_dir, partId: selectedPart, engine: candidateEngine, viewTab };
  const terminalAnnotation = ['completed', 'error'].includes(annotationTask?.status);
  const taskTotal = Math.max(1, annotationTask?.progress?.total || 3);
  const taskFraction = annotationTask?.status === 'completed' ? 1 : Math.max(0, Math.min(1, (annotationTask?.progress?.current || 0) / taskTotal));

  useEffect(() => {
    if (!workspaceRestored || annotationTask?.status !== 'completed' || !annotationTask.result) return;
    const identity = annotationTask.job_id || annotationTask.result.operation_id || annotationTask.result.timestamp;
    if (identity && shownCompletionRef.current === identity) return;
    shownCompletionRef.current = identity;
    const context = drawingContextRef.current;
    if (context.modelId === annotationTask.model_id && context.partId === annotationTask.part_id
        && context.engine === (annotationTask.result.candidate_engine || 'legacy_smart')
        && context.viewTab === 'smart_annotation') {
      setCustomDrawingResult(annotationTask.result);
      setShowFeatureLayer(false);
    }
  }, [annotationTask, workspaceRestored]);

  useEffect(() => {
    const modelId = results?.model_id || results?.output_dir;
    if (!modelId || !selectedPart || isFullAssemblyPartId(selectedPart) || candidateEngine === 'v3_aag') { setDrawingHistory([]); return; }
    let active = true;
    const savedDraft = readAnnotationDraft(window.sessionStorage, annotationDraftKey(user.id, modelId, selectedPart, candidateEngine));
    const editRevision = draftEditRevisionRef.current;
    setDrawingHistory([]);
    axios.get(`${API_BASE}/api/annotation/history/${encodeURIComponent(modelId)}/${encodeURIComponent(selectedPart)}?engine=${candidateEngine}`)
      .then(response => {
        if (!active) return;
        const entries = Array.isArray(response.data?.drawings) ? response.data.drawings : [];
        setDrawingHistory(entries);
        if (!savedDraft && editRevision === draftEditRevisionRef.current && entries[0]?.result?.annotation_settings?.length) {
          restoreDrawingDraft(entries[0].result.annotation_settings, modelId, selectedPart, candidateEngine);
        }
        if (entries[0]?.result) setCustomDrawingResult(current => current || entries[0].result);
      }).catch(() => undefined);
    return () => { active = false; };
  }, [results?.model_id, results?.output_dir, selectedPart, candidateEngine, annotationTask?.status, user.id]);

  useEffect(() => {
    let active = true;
    const restore = async () => {
      let job = null;
      try {
        const response = await axios.get(`${API_BASE}/api/annotation/jobs/active`);
        job = response.data?.job;
      } catch { /* The saved ID can still recover a completed job. */ }
      if (!active) return;
      const savedId = window.localStorage.getItem(`cad-annotation-job:${user.id}`);
      const id = job?.job_id || savedId;
      if (!id) return;
      setAnnotationTask(job);
      setAnnotationJobId(id);
      setAnnotationJobMessage(job?.message || '正在恢復標註工作');
      setAnnotationQueuePosition(job?.queue_position || 0);
      setAnnotationWorkerLimit(job?.worker_limit || 1);
      setIsRenderingDrawing(true);
      window.localStorage.setItem(`cad-annotation-job:${user.id}`, id);
    };
    restore();
    return () => { active = false; };
  }, [user.id]);

  useEffect(() => {
    if (!annotationJobId || terminalAnnotation) return;
    let stopped = false;
    let timer: ReturnType<typeof window.setTimeout>;
    const poll = async () => {
      try {
        const response = await axios.get(`${API_BASE}/api/annotation/jobs/${annotationJobId}`);
        if (stopped) return;
        const job = response.data;
        setAnnotationTask(job);
        setAnnotationJobMessage(job.message || '正在處理標註工作');
        setAnnotationQueuePosition(job.queue_position || 0);
        setAnnotationWorkerLimit(job.worker_limit || 1);
        if (['completed', 'error'].includes(job.status)) {
          setIsRenderingDrawing(false);
          return;
        }
      } catch (error: any) {
        if (stopped) return;
        if ([403, 404].includes(error?.response?.status)) {
          setAnnotationTask({ status: 'error', message: '此工作已失效或無法存取，請重新開啟模型。' });
          setAnnotationJobMessage('此工作已失效或無法存取，請重新開啟模型。');
          setIsRenderingDrawing(false);
          window.localStorage.removeItem(`cad-annotation-job:${user.id}`);
          return;
        }
        setAnnotationJobMessage('暫時無法取得工作狀態，正在重試…');
      }
      if (!stopped) timer = window.setTimeout(poll, 1000);
    };
    poll();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [annotationJobId, user.id, terminalAnnotation]);

  // --- AI CAD-RAG Tolerance Decision State ---
  const [aiRecommendations, setAiRecommendations] = useState<Record<string, any>>({});
  const [externalPredictionsByRule, setExternalPredictionsByRule] = useState<Record<string, any>>({});
  const [externalPredictionMeta, setExternalPredictionMeta] = useState<Record<string, any> | null>(null);
  const [isRecommendingTolerances, setIsRecommendingTolerances] = useState<boolean>(false);
  const [savedRecommendationScope] = useState(() => readRecommendationScope(user.id));
  const [experimentalTolerance, setExperimentalTolerance] = useState(user.role === 'ADMIN' && savedRecommendationScope.nativeEnabled);
  const [caseSource, setCaseSource] = useState(savedRecommendationScope.caseSource);
  const [caseCollections, setCaseCollections] = useState<any[]>([]);
  const [caseCustomers, setCaseCustomers] = useState<any[]>([]);
  const [sourceCustomerId, setSourceCustomerId] = useState(savedRecommendationScope.customerId);
  const [sourceCollectionIds, setSourceCollectionIds] = useState<string[]>(savedRecommendationScope.collectionIds);
  const [caseLibraryOpen, setCaseLibraryOpen] = useState(false);
  const [libraryArtifactId, setLibraryArtifactId] = useState<string | undefined>();
  const refreshCaseCollections = () => axios.get(`${API_BASE}/api/case-library/collections`).then(response => {
    const collections = response.data.collections || [];
    setCaseCollections(collections);
    const customers = response.data.customers || [];
    setCaseCustomers(customers);
    setSourceCustomerId(previous => customers.some((customer: any) => customer.id === previous) ? previous : '');
    setSourceCollectionIds(previous => { const valid = previous.filter(id => collections.some((item: any) => item.id === id)); return valid.length === previous.length ? previous : valid; });
  }).catch(() => undefined);
  useEffect(() => {
    const refresh = () => { void refreshCaseCollections(); };
    refresh();
    window.addEventListener('cad-case-library-changed', refresh);
    return () => window.removeEventListener('cad-case-library-changed', refresh);
  }, [user.id]);
  const recommendationRequestRef = useRef(0);
  const [toleranceStats, setToleranceStats] = useState<{ total_cases: number; categories: Record<string, number> } | null>(null);
  const [recommendSummary, setRecommendSummary] = useState<{ total_rules: number; high_confidence_count: number; product_family?: string; part_type?: string } | null>(null);
  const [recommendationScopeError, setRecommendationScopeError] = useState('');
  useEffect(() => {
    recommendationRequestRef.current++;
    setAiRecommendations({});
    setRecommendSummary(null);
    setIsRecommendingTolerances(false);
    setRuleConfig(previous => Object.fromEntries(Object.entries(previous).map(([id, config]) => [id,
      ['HISTORICAL_RAG', 'ENGINEER_PERSONAL'].includes(config.tolerance_source || '')
        ? { ...config, tolerance: '', tolerance_config: { mode: 'NONE' }, tolerance_source: 'MANUAL' as const } : config,
    ])));
  }, [candidateEngine, experimentalTolerance, selectedPart, results?.model_id, caseSource, sourceCollectionIds, sourceCustomerId]);
  const [recommendationTags, setRecommendationTags] = useState<any[]>([]);
  const [recommendationTagIds, setRecommendationTagIds] = useState<Set<string>>(() => new Set(savedRecommendationScope.tagIds));
  const [storageTagIds, setStorageTagIds] = useState<Set<string>>(new Set());
  const [recommendationTagMatch, setRecommendationTagMatch] = useState(savedRecommendationScope.match);
  useEffect(() => {
    saveRecommendationScope(user.id, { caseSource, customerId: sourceCustomerId, collectionIds: sourceCollectionIds,
      tagIds: [...recommendationTagIds], match: recommendationTagMatch, nativeEnabled: experimentalTolerance });
  }, [user.id, caseSource, sourceCustomerId, sourceCollectionIds, recommendationTagIds, recommendationTagMatch, experimentalTolerance]);
  const [evidenceViewer, setEvidenceViewer] = useState<{
    caseId: string;
    modelName: string;
    pdfUrl: string;
    svgUrl: string;
    mode: 'pdf' | 'svg';
  } | null>(null);

  useEffect(() => {
    let active = true;
    const restore = async () => {
      try {
        const response = await axios.get(`${API_BASE}/api/jobs/active`);
        if (!active) return;
        const job = response.data?.job;
        if (job) {
          setJobId(job.job_id);
          setStatus('processing');
          setProgressMsg(job.message || '正在恢復處理進度...');
          setProgress(job.progress || { current: 0, total: 0 });
          setQueuePosition(job.queue_position || 0);
          setAnalysisWorkerLimit(job.worker_limit || 1);
          setActiveJobFilename(job.filename || '');
          window.localStorage.setItem(`cad-active-job:${user.id}`, job.job_id);
          return;
        }
        const saved = readWorkspace(window.sessionStorage, user.id);
        if (saved) {
          const response = await axios.get(`${API_BASE}/api/model/${encodeURIComponent(saved.modelId)}`);
          if (!active) return;
          applyModelLocation(response.data, saved);
        }
      } catch (error: any) {
        if (active) {
          setStatus('idle');
          if ([403, 404].includes(error?.response?.status)) saveWorkspace(window.sessionStorage, user.id, null);
        }
      } finally { if (active) setWorkspaceRestored(true); }
    };
    restore();
    return () => { active = false; };
  }, [user.id]);

  useEffect(() => {
    if (!workspaceRestored) return;
    const modelId = results?.model_id || results?.output_dir;
    if (status === 'completed' && modelId) {
      saveWorkspace(window.sessionStorage, user.id, {
        modelId, partId: selectedPart, viewTab, engine: candidateEngine, drawing: customDrawingResult,
      });
    } else if (status === 'idle') saveWorkspace(window.sessionStorage, user.id, null);
  }, [workspaceRestored, status, results, selectedPart, viewTab, candidateEngine, customDrawingResult, user.id]);

  useEffect(() => {
    const isIdleHome =
      workspaceRestored &&
      (status === 'idle' || !status) &&
      !file &&
      !fileOld &&
      !fileNew &&
      !jobId;
    onWorkspaceStatusChange?.(isIdleHome ? 'idle' : (status || 'busy'));
  }, [workspaceRestored, status, file, fileOld, fileNew, jobId, onWorkspaceStatusChange]);

  useEffect(() => {
    axios.get(`${API_BASE}/api/annotation/templates`)
      .then(res => {
        if (Array.isArray(res.data?.templates)) {
          setAnnotationTemplates(res.data.templates);
          if (res.data.templates.length > 0) {
            setSelectedTemplateId(res.data.templates[0].id);
          }
        }
      })
      .catch(err => console.error('Failed to load annotation templates:', err));

    axios.get(`${API_BASE}/api/tolerance/stats`)
      .then(res => {
        if (res.data?.status === 'ok') {
          setToleranceStats(res.data);
        }
      })
      .catch(err => console.error('Failed to load tolerance stats:', err));

    axios.get(`${API_BASE}/api/recommendation-tags`)
      .then(res => {
        const tags = res.data?.tags || [];
        setRecommendationTags(tags);
        setRecommendationTagIds(previous => {
          const valid = [...previous].filter(id => tags.some((tag: any) => tag.id === id));
          return valid.length === previous.size ? previous : new Set(valid);
        });
      })
      .catch(err => console.error('Failed to load recommendation tags:', err));
  }, []);

  useEffect(() => {
    const restored = restoredDrawingRef.current;
    setCustomDrawingResult(restored?.partId === selectedPart ? restored.drawing : null);
    restoredDrawingRef.current = null;
    setDrawingPan({ x: 0, y: 0 });
    setAnnotationZoom(1);
    setAiRecommendations({});
    setExternalPredictionsByRule({});
    setExternalPredictionMeta(null);
    setRecommendSummary(null);
  }, [selectedPart]);

  useEffect(() => {
    let active = true;
    if (viewTab !== 'features3d') {
      setShowFeatureLayer(false);
    }
    loadedDraftKeyRef.current = null;
    setFeatureRecords([]);
    setSelectedFeatureIds(new Set());
    setCandidateRules([]);
    setSelectedRuleIds(new Set());
    setCandidateEngineMeta(null);
    setAnalysisLoadError(null);

    const modelId = results?.model_id || results?.output_dir || jobId;
    const partsMapForFeatures: Record<string, any> = results?.parts_map || {};
    const selectedData = selectedPart ? partsMapForFeatures[selectedPart] : null;

    if (
      !selectedPart ||
      isFullAssemblyPartId(selectedPart) ||
      (viewTab === 'smart_annotation' && candidateEngine === 'v3_aag')
    ) {
      setIsLoadingFeatures(false);
      setIsLoadingCandidateRules(false);
      setIsReanalyzingPart(false);
      return;
    }

    setIsLoadingFeatures(true);
    setIsLoadingCandidateRules(!!modelId);
    const forceRefresh = forceReanalysisRef.current;
    forceReanalysisRef.current = false;
    const refreshParam = forceRefresh ? '&refresh=true' : '';
    const cachePrefix = JSON.stringify([user.id, modelId]) + ':';
    const featureKey = cachePrefix + JSON.stringify([selectedPart, 'features']);
    const candidateKey = cachePrefix + JSON.stringify([selectedPart, candidateEngine]);
    if (forceRefresh) analysisCacheRef.current.invalidate(cachePrefix);

    // 優先調用後端即時 3D 特徵動態提取 API (保證 100% 所有零件/新舊模型皆有 3D 特徵)
    if (modelId) {
      analysisCacheRef.current.load(featureKey, () =>
        axios.get(`${API_BASE}/api/features/${modelId}/${selectedPart}${forceRefresh ? '?refresh=true' : ''}`).then(response => ({ data: response.data })))
        .then(res => {
          if (!active) return;
          const records = Array.isArray(res.data?.records) ? res.data.records : [];
          if (forceRefresh && res.data?.stl_url && !selectedData?.stl) {
            setResults((previous: any) => ({
              ...previous,
              parts_map: {
                ...(previous?.parts_map || {}),
                [selectedPart]: {
                  ...(previous?.parts_map?.[selectedPart] || {}),
                  stl: res.data.stl_url,
                },
              },
            }));
          }
          if (records.length > 0) {
            setFeatureRecords(records);
            const topKeyFeatures = records.filter((r: any) => {
              const type = (r.type || '').toLowerCase();
              return !type.includes('fillet') && !type.includes('round');
            });
            const initialSelected = (topKeyFeatures.length <= 15 ? topKeyFeatures : topKeyFeatures.slice(0, 12)).map((r: any) => r.id);
            setSelectedFeatureIds(new Set(initialSelected));
            return;
          }
          if (selectedData?.features_json) {
            axios.get(`${API_BASE}${selectedData.features_json}?t=${Date.now()}`)
              .then(res2 => {
                if (!active) return;
                const recs = Array.isArray(res2.data) ? res2.data : [];
                setFeatureRecords(recs);
                const topKeyFeatures = recs.filter((r: any) => {
                  const type = (r.type || '').toLowerCase();
                  return !type.includes('fillet') && !type.includes('round');
                });
                const initial = (topKeyFeatures.length <= 15 ? topKeyFeatures : topKeyFeatures.slice(0, 12)).map((r: any) => r.id);
                setSelectedFeatureIds(new Set(initial));
              })
              .catch(() => {});
          }
        })
        .catch(err => {
          if (!active) return;
          console.error('Dynamic feature API error:', err);
          if (selectedData?.features_json) {
            axios.get(`${API_BASE}${selectedData.features_json}?t=${Date.now()}`)
              .then(res2 => {
                if (!active) return;
                const recs = Array.isArray(res2.data) ? res2.data : [];
                setFeatureRecords(recs);
                const topKeyFeatures = recs.filter((r: any) => {
                  const type = (r.type || '').toLowerCase();
                  return !type.includes('fillet') && !type.includes('round');
                });
                const initial = (topKeyFeatures.length <= 15 ? topKeyFeatures : topKeyFeatures.slice(0, 12)).map((r: any) => r.id);
                setSelectedFeatureIds(new Set(initial));
              })
              .catch(() => {
                if (!active) return;
                setFeatureRecords([]);
                setSelectedFeatureIds(new Set());
              });
          }
        })
        .finally(() => {
          if (!active) return;
          setIsLoadingFeatures(false);
        });

      // 提取候選標註幾何規則 (僅限已封存 V1/V2 引擎；V3 AAG 由獨立模組直接呼叫 /api/v3/analyse)
      if (candidateEngine === 'v3_aag') {
        setIsLoadingCandidateRules(false);
      } else {
      analysisCacheRef.current.load(candidateKey, () =>
        axios.get(`${API_BASE}/api/annotation/candidate-rules/${modelId}/${selectedPart}?engine=${candidateEngine}${refreshParam}`).then(response => ({ data: response.data })))
        .then(res => {
          if (!active) return;
          const rules = Array.isArray(res.data?.rules) ? res.data.rules : [];
          setCandidateEngineMeta({
            engine: res.data?.candidate_engine || candidateEngine,
            schemaVersion: res.data?.candidate_schema_version,
            analysisMethod: res.data?.analysis_method,
            cached: !!res.data?.cached,
            summary: res.data?.summary || null,
          });
          setCandidateRules(rules);
          const initialCfg: Record<string, any> = {};
          rules.forEach((r: any) => {
            const rId = r.rule_id || r.id;
            const rawSides = r.sides || r.side || 'BOTTOM';
            const sides = Array.isArray(rawSides) ? rawSides : [rawSides];
            initialCfg[rId] = {
              enabled: !!r.enabled,
              preferred_view: r.preferred_view || r.view || 'front',
              views: r.target_views || r.views || ['front'],
              tolerance: r.tolerance !== undefined ? r.tolerance : (r.default_tolerance || ''),
              sides: sides,
              side: sides[0] || 'BOTTOM',
              baseline: r.baseline || 'NONE',
              prefix: r.prefix !== undefined ? r.prefix : (r.default_prefix || '')
            };
          });

          // 新版使用後端的驗證/零件類型政策；舊版維持既有核心特徵排序。
          const resolvedEngine = res.data?.candidate_engine || candidateEngine;
          const defaultSelectedIds = defaultCandidateRuleIds(rules, resolvedEngine, 15);
          const draftKey = annotationDraftKey(user.id, modelId, selectedPart, resolvedEngine);
          const draft = readAnnotationDraft(window.sessionStorage, draftKey);
          const knownIds = new Set(rules.map((rule: any) => rule.rule_id || rule.id));
          setSelectedRuleIds(new Set(draft ? draft.selectedIds.filter(id => knownIds.has(id)) : defaultSelectedIds));
          setRuleConfig(Object.fromEntries(Object.entries(initialCfg).map(([id, config]) => [id, { ...config, ...(draft?.config[id] || {}) }])));
          loadedDraftKeyRef.current = draftKey;
        })
        .catch(err => {
          if (!active) return;
          console.error('Candidate rules fetch error:', err);
          setCandidateEngineMeta(null);
          setCandidateRules([]);
          setSelectedRuleIds(new Set());
          setAnalysisLoadError(err?.response?.data?.detail || '標註特徵解析失敗，請重新解析此零件。');
        })
        .finally(() => {
          if (!active) return;
          setIsLoadingCandidateRules(false);
        });
      }
    } else if (selectedData?.features_json) {
      axios.get(`${API_BASE}${selectedData.features_json}?t=${Date.now()}`)
        .then(res => {
          if (!active) return;
          const records = Array.isArray(res.data) ? res.data : [];
          setFeatureRecords(records);
          const topKeyFeatures = records.filter((r: any) => {
            const type = (r.type || '').toLowerCase();
            return !type.includes('fillet') && !type.includes('round');
          });
          const initialSelected = (topKeyFeatures.length <= 15 ? topKeyFeatures : topKeyFeatures.slice(0, 12)).map((r: any) => r.id);
          setSelectedFeatureIds(new Set(initialSelected));
        })
        .catch(err => {
          if (!active) return;
          console.error('Feature records load error:', err);
          setFeatureRecords([]);
          setSelectedFeatureIds(new Set());
        })
        .finally(() => {
          if (!active) return;
          setIsLoadingFeatures(false);
        });
    } else {
      setIsLoadingCandidateRules(false);
    }
    return () => { active = false; };
  }, [results, selectedPart, jobId, candidateEngine, viewTab, analysisRefreshToken, user.id]);

  useEffect(() => {
    if (!isLoadingFeatures && !isLoadingCandidateRules) {
      setIsReanalyzingPart(false);
    }
  }, [isLoadingFeatures, isLoadingCandidateRules]);

  useEffect(() => {
    if (status !== 'completed' || (viewTab !== 'smart_annotation' && !isFullAssemblyPartId(selectedPart)) || candidateEngine !== 'v3_aag') {
      setIsV3PartBusy(false);
      setV3BusyLabel('');
    }
  }, [status, viewTab, candidateEngine, selectedPart]);

  const reanalyzeSelectedPart = () => {
    if (!selectedPart || isFullAssemblyPartId(selectedPart) || user.role !== 'ADMIN') return;
    forceReanalysisRef.current = true;
    setIsReanalyzingPart(true);
    setAnalysisLoadError(null);
    setAnalysisRefreshToken(value => value + 1);
  };

  const reanalyzeWholeModel = async () => {
    const modelId = results?.model_id || results?.output_dir || jobId;
    if (!modelId || isSubmittingModelReanalysis) return;
    if (!window.confirm('將把此模型重新送入完整 CAD 解析佇列。既有工程師標註與操作紀錄會保留，是否繼續？')) return;

    analysisCacheRef.current.invalidate(JSON.stringify([user.id, modelId]) + ':');
    clearV4PanelCache(modelId);
    setIsSubmittingModelReanalysis(true);
    try {
      const res = await axios.post(`${API_BASE}/api/models/${modelId}/reanalyze`);
      const nextJobId = res.data?.job_id;
      if (!nextJobId) throw new Error('後端未回傳重新解析工作編號');
      setJobId(nextJobId);
      setQueuePosition(res.data?.queue_position || 0);
      setAnalysisWorkerLimit(res.data?.worker_limit || 1);
      setActiveJobFilename(res.data?.filename || modelId);
      setProgress(res.data?.progress || { current: 0, total: 0 });
      setProgressMsg(res.data?.message || '完整模型重新解析已加入佇列');
      window.localStorage.setItem(`cad-active-job:${user.id}`, nextJobId);
      setStatus('processing');
    } catch (err: any) {
      const detail = err?.response?.data?.detail;
      const activeJob = detail?.job;
      if (activeJob?.job_id) {
        setJobId(activeJob.job_id);
        setQueuePosition(activeJob.queue_position || 0);
        setAnalysisWorkerLimit(activeJob.worker_limit || 1);
        setActiveJobFilename(activeJob.filename || modelId);
        setProgress(activeJob.progress || { current: 0, total: 0 });
        setProgressMsg(activeJob.message || detail.message || '模型工作進行中');
        window.localStorage.setItem(`cad-active-job:${user.id}`, activeJob.job_id);
        setStatus('processing');
      } else {
        alert(`無法重新解析完整模型：${typeof detail === 'string' ? detail : (detail?.message || err.message)}`);
      }
    } finally {
      setIsSubmittingModelReanalysis(false);
    }
  };

  const toggleFeature = (id: string) => {
    setSelectedFeatureIds(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const selectAllFeatures = (ids?: string[]) => {
    if (ids && ids.length > 0) {
      setSelectedFeatureIds(prev => {
        const next = new Set(prev);
        ids.forEach(i => next.add(i));
        return next;
      });
    } else {
      setSelectedFeatureIds(new Set(featureRecords.map(f => f.id)));
    }
  };

  const deselectAllFeatures = (ids?: string[]) => {
    if (ids && ids.length > 0) {
      setSelectedFeatureIds(prev => {
        const next = new Set(prev);
        ids.forEach(i => next.delete(i));
        return next;
      });
    } else {
      setSelectedFeatureIds(new Set());
    }
  };

  const toggleRule = (ruleId: string) => {
    draftEditRevisionRef.current++;
    const rule = candidateRules.find(item => (item.rule_id || item.id) === ruleId);
    if (rule?.render_eligible === false) return;
    setSelectedRuleIds(prev => {
      const next = new Set(prev);
      if (next.has(ruleId)) next.delete(ruleId);
      else next.add(ruleId);
      return next;
    });
  };

  const toggleRuleDetails = (ruleId: string) => {
    setExpandedRuleIds(previous => {
      const next = new Set(previous);
      if (next.has(ruleId)) next.delete(ruleId);
      else next.add(ruleId);
      return next;
    });
  };

  const toggleControllerSection = (sectionId: string) => {
    setCollapsedControllerSections(previous => {
      const next = new Set(previous);
      if (next.has(sectionId)) next.delete(sectionId);
      else next.add(sectionId);
      return next;
    });
  };

  const focusAnnotationRuleFrom3D = (ruleId: string) => {
    setFocusedFeatureId(ruleId);
    setRuleFilter('ALL');
    setRuleSearch('');
    setExpandedRuleIds(previous => new Set(previous).add(ruleId));
    window.setTimeout(() => {
      ruleCardRefs.current[ruleId]?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }, 0);
  };

  const selectAllRules = (ids?: string[]) => {
    draftEditRevisionRef.current++;
    if (ids && ids.length > 0) {
      setSelectedRuleIds(prev => {
        const next = new Set(prev);
        ids.forEach(i => next.add(i));
        return next;
      });
    } else {
      setSelectedRuleIds(new Set(
        candidateRules
          .filter(r => r.render_eligible !== false)
          .map(r => r.id || r.rule_id)
      ));
    }
  };

  const deselectAllRules = (ids?: string[]) => {
    if (ids && ids.length > 0) {
      setSelectedRuleIds(prev => {
        const next = new Set(prev);
        ids.forEach(i => next.delete(i));
        return next;
      });
    } else {
      setSelectedRuleIds(new Set());
    }
  };

  const updateRuleConfig = (ruleId: string, updates: Partial<{
    enabled: boolean;
    preferred_view: string;
    views: string[];
    target_views: string[];
    tolerance: string;
    side: string;
    sides: string[];
    baseline: string;
    offset: number;
    prefix: string;
    tolerance_config: Record<string, any>;
    tolerance_source: 'HISTORICAL_RAG' | 'ENGINEER_PERSONAL' | 'EXTERNAL_NEURAL_MODEL' | 'MANUAL';
    external_prediction_metadata: Record<string, any>;
  }>) => {
    draftEditRevisionRef.current++;
    setRuleConfig(prev => ({
      ...prev,
      [ruleId]: {
        ...(prev[ruleId] || {}),
        ...updates
      }
    }));
  };

  const applyToleranceSource = (ruleId: string, source: 'HISTORICAL_RAG' | 'EXTERNAL_NEURAL_MODEL') => {
    const historical = aiRecommendations[ruleId];
    const external = externalPredictionsByRule[ruleId];
    if (source === 'EXTERNAL_NEURAL_MODEL' && external) {
      updateRuleConfig(ruleId, {
        tolerance: external.formatted_display || external.tolerance_str || '',
        tolerance_config: external.tolerance_config || { mode: external.predicted_mode || 'NONE' },
        tolerance_source: source,
        external_prediction_metadata: {
          provider: externalPredictionMeta?.provider,
          model_name: externalPredictionMeta?.model_name,
          model_version: externalPredictionMeta?.model_version,
          confidence: external.confidence,
        },
      });
      return;
    }
    if (historical) {
      const placement = historical.engineer_placement_recommendation || {};
      const personalSource = historical.tier_level === 'TIER_0_ENGINEER_PREFERENCE';
      updateRuleConfig(ruleId, {
        tolerance: historical.tolerance_str !== undefined ? historical.tolerance_str : (historical.fit_class || ''),
        tolerance_config: historical.tolerance_config || { mode: historical.recommended_mode || 'NONE' },
        tolerance_source: personalSource ? 'ENGINEER_PERSONAL' : 'HISTORICAL_RAG',
        ...(placement.preferred_view ? { preferred_view: placement.preferred_view, views: [placement.preferred_view] } : {}),
        ...(placement.side ? { side: placement.side, sides: [placement.side] } : {}),
        ...(placement.baseline ? { baseline: placement.baseline } : {}),
        ...(typeof placement.offset === 'number' ? { offset: placement.offset } : {}),
        external_prediction_metadata: {},
      });
    }
  };

  const handleAiRecommendTolerances = async () => {
    const modelId = results?.model_id || results?.output_dir || jobId;
    if (!modelId || !selectedPart) {
      alert('請先從左側選擇零件！');
      return;
    }

    const requestVersion = ++recommendationRequestRef.current;
    const usingNative = user.role === 'ADMIN' && candidateEngine === 'experimental_v026' && experimentalTolerance;
    setIsRecommendingTolerances(true);
    setRecommendationScopeError('');
    try {
      if (usingNative) {
        const health = await axios.get(`${API_BASE}/api/health`);
        if (requestVersion !== recommendationRequestRef.current) return;
        if (health.data?.recommendation_scope_version !== 2) {
          setRecommendSummary(null);
          setAiRecommendations({});
          setRecommendationScopeError('後端尚未載入新版推薦分類。請至系統管理中心的服務控制重新啟動後端，再執行推薦。');
          return;
        }
      }
      const recommendationPayload = {
        model_id: modelId,
        part_id: selectedPart,
        candidate_rules: candidateRules,
        case_source: caseSource,
        collection_ids: sourceCollectionIds,
        private_customer_id: usingNative && caseSource !== 'COMPANY' ? sourceCustomerId || null : null,
        recommendation_tag_ids: usingNative ? caseSource === 'PERSONAL' ? [] : [...recommendationTagIds].filter(id => recommendationTags.some(tag => tag.id === id && tag.dimension !== 'COMPANY_DATABASE')) : Array.from(recommendationTagIds),
        recommendation_tag_match: recommendationTagMatch,
      };
      const res = usingNative
        ? await axios.post(`${API_BASE}/api/tolerance/experimental/recommend`, recommendationPayload)
        : await axios.post(`${API_BASE}/api/tolerance/recommend`, recommendationPayload);
      if (requestVersion !== recommendationRequestRef.current) return;

      if (res.data?.status === 'ok') {
        const recs: Record<string, any> = res.data.recommendations || {};
        setAiRecommendations(recs);
        const externalSet = res.data.external_prediction_set || null;
        setExternalPredictionsByRule(externalSet?.predictions_by_rule || {});
        setExternalPredictionMeta(externalSet ? {
          provider: externalSet.provider,
          model_name: externalSet.model_name,
          model_version: externalSet.model_version,
          model_artifact_id: externalSet.model_artifact_id,
          received_at_utc: externalSet.received_at_utc,
        } : null);
        setRecommendSummary({
          total_rules: res.data.total_rules || Object.keys(recs).length,
          high_confidence_count: res.data.high_confidence_count || 0,
          product_family: res.data.product_family || '',
          part_type: res.data.part_type || '',
        });

        // 自動將推薦公差注入到 ruleConfig 中
        setRuleConfig(prev => {
          const nextCfg = { ...prev };
          Object.entries(recs).forEach(([rId, rec]: [string, any]) => {
            const existing = nextCfg[rId] || {};
            const placement = rec.engineer_placement_recommendation || {};
            const personalSource = rec.tier_level === 'TIER_0_ENGINEER_PREFERENCE';
            // REVIEW_CANDIDATE is deliberately visible but never silently
            // adopted.  The engineer must inspect its source drawing and use
            // the explicit adoption control on the recommendation card.
            if (['TIER_REVIEW_CANDIDATE', 'NOT_APPLICABLE'].includes(rec.tier_level)) return;
            if (usingNative && (rec.decision_status === 'REVIEW_REQUIRED' || (rec.confidence || 0) < .85)) return;
            nextCfg[rId] = {
              ...existing,
              ...(existing.tolerance_source === 'EXTERNAL_NEURAL_MODEL' ? {} : {
                tolerance: rec.tolerance_str !== undefined ? rec.tolerance_str : (rec.fit_class || ''),
                tolerance_config: rec.tolerance_config || { mode: rec.recommended_mode || 'NONE' },
                tolerance_source: personalSource ? 'ENGINEER_PERSONAL' : 'HISTORICAL_RAG',
                ...(placement.preferred_view ? { preferred_view: placement.preferred_view, views: [placement.preferred_view] } : {}),
                ...(placement.side ? { side: placement.side, sides: [placement.side] } : {}),
                ...(placement.baseline ? { baseline: placement.baseline } : {}),
                ...(typeof placement.offset === 'number' ? { offset: placement.offset } : {}),
              })
            };
          });
          return nextCfg;
        });

        // 高信心度的規則自動勾選
        const highConfIds = Object.entries(recs)
              .filter(([_, rec]: [string, any]) => (
                ['TIER_0_ENGINEER_PREFERENCE', 'TIER_1_RAG_MATCH'].includes(rec.tier_level)
                && (rec.confidence || 0) >= 0.85
              ))
          .map(([rId]) => rId);
        
        if (highConfIds.length > 0) {
          setSelectedRuleIds(prev => {
            const next = new Set(prev);
            highConfIds.forEach(id => next.add(id));
            return next;
          });
        }
      }
    } catch (err: any) {
      if (requestVersion !== recommendationRequestRef.current) return;
      console.error('AI tolerance recommendation error:', err);
      alert(`AI 智慧推薦公差失敗: ${err?.response?.data?.detail || err.message}`);
    } finally {
      if (requestVersion === recommendationRequestRef.current) setIsRecommendingTolerances(false);
    }
  };

  const handleSaveAsHistoricalCase = async (ruleId: string) => {
    const rec = aiRecommendations[ruleId];
    const external = externalPredictionsByRule[ruleId];
    const cfg = ruleConfig[ruleId] || {};
    const rule = candidateRules.find(r => (r.id || r.rule_id) === ruleId);
    if (!rule) return;
    const modelId = results?.model_id || results?.output_dir || jobId;
    const dimType = String(rule.dim_type || rule.category || '').toUpperCase();
    const nominal = Number(rule.nominal_value || 0);
    const nominalDimensions = dimType.includes('DIAMETER')
      ? { diameter: nominal }
      : dimType.includes('RADIUS')
        ? { radius: nominal }
        : { length: nominal };

    try {
      const res = await axios.post(`${API_BASE}/api/tolerance/save-case`, {
        part_type: recommendSummary?.part_type || rule.part_type || 'GENERAL',
        feature_type: rule.feature_type || rule.category || 'unknown',
        inferred_role: rec?.inferred_role || rule.inferred_role || rule.role || 'UNKNOWN',
        nominal_dimensions: nominalDimensions,
        tolerance_config: cfg.tolerance_config || { mode: 'FIT', fit_class: cfg.tolerance },
        neighbor_types: [],
        boundary_position: 'INTERIOR',
        description: `工程師於 UI 審定之 ${ruleId} 公差案例`,
        source_metadata: {
          model_id: modelId,
          part_id: selectedPart,
          rule_id: ruleId,
          decision_source: cfg.tolerance_source || 'MANUAL',
          external_model: cfg.tolerance_source === 'EXTERNAL_NEURAL_MODEL' ? {
            provider: externalPredictionMeta?.provider,
            model_name: externalPredictionMeta?.model_name,
            model_version: externalPredictionMeta?.model_version,
            confidence: external?.confidence,
          } : null,
        }
      });
      if (res.data?.status === 'ok') {
        alert(`已成功將 ${ruleId} 公差案例存入歷史案例庫（總數: ${res.data.total_cases} 筆）！`);
        setToleranceStats(prev => prev ? { ...prev, total_cases: res.data.total_cases } : null);
      }
    } catch (err: any) {
      alert(`儲存案例失敗: ${err?.message}`);
    }
  };

  const handleApplyTemplate = (templateId: string) => {
    if (!templateId || candidateRules.length === 0) return;
    axios.post(`${API_BASE}/api/annotation/apply-template`, {
      template_id: templateId,
      feature_records: candidateRules
    })
      .then(res => {
        if (res.data?.records) {
          const updated = res.data.records;
          setCandidateRules(updated);
          const newConfig: Record<string, any> = {};
          const newSelectedIds = new Set<string>();
          updated.forEach((r: any) => {
            const rId = r.id || r.rule_id;
            newConfig[rId] = {
              enabled: !!r.enabled,
              preferred_view: r.preferred_view || r.view || 'front',
              tolerance: r.tolerance !== undefined ? r.tolerance : (r.default_tolerance || ''),
              side: r.side || 'BOTTOM',
              baseline: r.baseline || 'NONE',
              prefix: r.prefix !== undefined ? r.prefix : (r.default_prefix || '')
            };
            if (r.enabled) newSelectedIds.add(rId);
          });
          setRuleConfig(newConfig);
          setSelectedRuleIds(newSelectedIds);
        }
      })
      .catch(err => console.error('Error applying template:', err));
  };

  const handleResetToDefault = () => {
    const defaultSelectedIds = defaultCandidateRuleIds(candidateRules, candidateEngine, 15);
    setSelectedRuleIds(new Set(defaultSelectedIds));

    const resetCfg: Record<string, any> = { ...ruleConfig };
    candidateRules.forEach((r: any) => {
      const rId = r.id || r.rule_id;
      resetCfg[rId] = {
        ...(resetCfg[rId] || {}),
        views: r.target_views || r.views || ['front', 'top', 'right'],
        preferred_view: r.preferred_view || r.view || 'front',
        tolerance: r.tolerance !== undefined ? r.tolerance : (r.default_tolerance || ''),
        side: r.side || 'BOTTOM',
      };
    });
    setRuleConfig(resetCfg);
  };

  const handleRenderCustomDrawing = async () => {
    const modelId = results?.model_id || results?.output_dir || jobId;
    if (!modelId || !selectedPart) {
      alert('請先從左側選擇零件！');
      return;
    }

    let queuedJob = false;
    setIsRenderingDrawing(true);
    try {
      const payloadRules = candidateRules.map(r => {
        const rId = r.rule_id || r.id;
        const cfg = ruleConfig[rId] || {};
        const views = cfg.views || cfg.target_views || r.target_views || r.views || [cfg.preferred_view || r.preferred_view || r.view || 'front'];
        const rawSides = cfg.sides || cfg.side || r.sides || r.side || ['BOTTOM'];
        const sides = Array.isArray(rawSides) ? rawSides : [rawSides];
        const tolCfg = cfg.tolerance_config !== undefined ? cfg.tolerance_config : r.tolerance_config;
        return {
          ...r,
          enabled: selectedRuleIds.has(rId),
          views: views,
          target_views: views,
          sides: sides,
          side: sides[0] || 'BOTTOM',
          preferred_view: cfg.preferred_view || r.preferred_view || r.view || 'front',
          tolerance_config: tolCfg,
          tolerance: cfg.tolerance !== undefined ? cfg.tolerance : (r.tolerance || r.default_tolerance || ''),
          tolerance_source: cfg.tolerance_source || 'MANUAL',
          external_prediction_metadata: cfg.external_prediction_metadata || {},
          prefix: cfg.prefix !== undefined ? cfg.prefix : (r.prefix || r.default_prefix || ''),
          baseline: cfg.baseline || r.baseline || 'NONE',
          offset: cfg.offset !== undefined ? cfg.offset : r.offset
        };
      });

      const res = await axios.post(`${API_BASE}/api/annotation/render`, {
        model_id: modelId,
        part_id: selectedPart,
        candidate_engine: candidateEngine,
        include_half_section: candidateEngine === 'experimental_v026' && includeHalfSection,
        feature_records: payloadRules,
        storage_tag_ids: Array.from(storageTagIds),
        title_info: {
          part_name: `${selectedPart} (SMART ANNOTATED)`,
          drawing_no: `DWG-${selectedPart}-001`,
          model_code: modelId
        }
      });

      if (res.data?.status === 'ok') {
        setAnnotationJobId(null);
        window.localStorage.removeItem(`cad-annotation-job:${user.id}`);
        setAnnotationTask({ status: 'completed', model_id: modelId, part_id: selectedPart, result: res.data, message: '已載入工程圖成果' });
        setCustomDrawingResult({
          dxf_url: res.data.dxf_url,
          pdf_url: res.data.pdf_url,
          svg_url: res.data.svg_url,
          png_url: res.data.png_url,
          timestamp: res.data.timestamp,
          operation_id: res.data.operation_id,
          artifact_id: res.data.artifact_id,
          candidate_engine: res.data.candidate_engine,
          primary_view: res.data.primary_view,
          report_url: res.data.report_url,
          multiview_files: res.data.multiview_files,
          multiview_layout: res.data.multiview_layout,
          half_section_file: res.data.half_section_file,
        });
      } else if (res.data?.job_id && ['queued', 'processing', 'finalizing'].includes(res.data.status)) {
        queuedJob = true;
        setAnnotationTask(res.data);
        setAnnotationJobId(res.data.job_id);
        setAnnotationJobMessage(res.data.message || '標註工作已加入佇列');
        setAnnotationQueuePosition(res.data.queue_position || 0);
        setAnnotationWorkerLimit(res.data.worker_limit || 1);
        window.localStorage.setItem(`cad-annotation-job:${user.id}`, res.data.job_id);
      }
    } catch (err: any) {
      console.error('Render custom drawing error:', err);
      const detail = err?.response?.data?.detail;
      if (detail?.job?.job_id) {
        queuedJob = true;
        setAnnotationTask(detail.job);
        setAnnotationJobId(detail.job.job_id);
        setAnnotationJobMessage(detail.job.message || detail.message || '此帳號已有標註工作進行中');
        setAnnotationQueuePosition(detail.job.queue_position || 0);
        setAnnotationWorkerLimit(detail.job.worker_limit || 1);
        window.localStorage.setItem(`cad-annotation-job:${user.id}`, detail.job.job_id);
      } else {
        alert(`標註工程圖產生失敗：${typeof detail === 'string' ? detail : (detail?.message || err.message)}`);
      }
    } finally {
      if (!queuedJob) setIsRenderingDrawing(false);
    }
  };

  const handleSaveNewTemplate = async () => {
    if (!newTemplateName.trim()) return;

    const rules: any[] = [];
    candidateRules.forEach(r => {
      const rId = r.rule_id || r.id;
      if (selectedRuleIds.has(rId)) {
        const cfg = ruleConfig[rId] || {};
        const reusableRole = String(r.measurement_role || r.semantic || r.role || rId);
        const reusablePattern = `^${reusableRole.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}$`;
        rules.push({
          feature_type: r.category || r.dim_type,
          role_pattern: reusablePattern,
          enabled: true,
          preferred_view: cfg.preferred_view || r.preferred_view || 'front',
          tolerance: cfg.tolerance || r.default_tolerance || '',
          side: cfg.side || r.side || 'BOTTOM',
          baseline: cfg.baseline || r.baseline || 'NONE',
          rank: r.rank || 1
        });
      }
    });

    try {
      const res = await axios.post(`${API_BASE}/api/annotation/templates`, {
        name: newTemplateName.trim(),
        description: newTemplateDesc.trim() || `自訂標註樣板 (${new Date().toLocaleDateString()})`,
        target_type: 'CUSTOM',
        candidate_engine: candidateEngine,
        // TODO: add part-family similarity scoring before automatic cross-model application.
        rules: rules
      });

      if (res.data?.template) {
        setAnnotationTemplates(prev => [...prev, res.data.template]);
        setSelectedTemplateId(res.data.template.id);
        setSaveTemplateModalOpen(false);
        setNewTemplateName('');
        setNewTemplateDesc('');
        alert(`樣板「${res.data.template.name}」已儲存！`);
      }
    } catch (err: any) {
      alert(`儲存樣板失敗: ${err?.response?.data?.detail || err.message}`);
    }
  };

  const handleDeleteTemplate = async (templateId: string) => {
    if (!confirm('確定要刪除此樣板嗎？')) return;
    try {
      await axios.delete(`${API_BASE}/api/annotation/templates/${templateId}`);
      setAnnotationTemplates(prev => prev.filter(t => t.id !== templateId));
      setSelectedTemplateId('general_mechanical_preset');
    } catch (err: any) {
      alert(`刪除樣板失敗: ${err?.response?.data?.detail || err.message}`);
    }
  };

  // Loading dots
  const [dots, setDots] = useState('');
  useEffect(() => {
    if (status === 'processing') {
      const id = setInterval(() => {
        setDots(d => d.length >= 3 ? '' : d + '.');
      }, 500);
      return () => clearInterval(id);
    }
  }, [status]);

  // --- Resizable Sidebar State ---
  const [sidebarWidth, setSidebarWidth] = useState<number>(320);
  const isResizing = useRef(false);

  const handleMouseMove = React.useCallback((e: MouseEvent) => {
    if (!isResizing.current) return;
    setSidebarWidth(Math.max(260, Math.min(e.clientX, window.innerWidth - 50)));
  }, []);

  const handleMouseUp = React.useCallback(() => {
    isResizing.current = false;
    document.removeEventListener('mousemove', handleMouseMove);
    document.removeEventListener('mouseup', handleMouseUp);
    document.body.style.userSelect = '';
    document.body.style.cursor = '';
  }, [handleMouseMove]);

  const startResizing = React.useCallback(() => {
    isResizing.current = true;
    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';
  }, [handleMouseMove, handleMouseUp]);

  useEffect(() => {
    if (status === 'idle' || !status) {
      axios.get(`${API_BASE}/api/models`).then(res => {
        setExistingModels(res.data.models || []);
      }).catch(err => console.error(err));
      if (user.role === 'ADMIN') {
        axios.get(`${API_BASE}/api/examples`).then(res => {
          setExampleTree(res.data.example_tree || null);
        }).catch(err => console.error(err));
        axios.get(`${API_BASE}/api/processed/fan-20260625`).then(res => {
          setProcessedTree(res.data.processed_tree || null);
        }).catch(err => console.error(err));
      } else {
        setExampleTree(null);
        setProcessedTree(null);
      }
    }
  }, [status, user.role]);

  // Poll for status
  useEffect(() => {
    let interval: any;
    let consecutiveNetworkErrors = 0;
    let pollInFlight = false;
    if (status === 'processing' && jobId) {
      interval = setInterval(async () => {
        if (pollInFlight) return;
        pollInFlight = true;
        try {
          const res = await axios.get(`${API_BASE}/api/status/${jobId}`, { timeout: 8000 });
          consecutiveNetworkErrors = 0;
          setProgressMsg(res.data.message);
          const nextProgress = res.data.progress || {};
          setProgress({
            current: nextProgress.current ?? res.data.current ?? 0,
            total: nextProgress.total ?? res.data.total ?? 0,
          });
          setQueuePosition(res.data.queue_position || 0);
          setAnalysisWorkerLimit(res.data.worker_limit || 1);
          setActiveJobFilename(res.data.filename || '');
          if (res.data.logs) {
            setLogs(res.data.logs);
          }

          if (res.data.status === 'completed') {
            clearInterval(interval);
            window.localStorage.removeItem(`cad-active-job:${user.id}`);
            fetchResults(jobId);
          } else if (res.data.status === 'error') {
            clearInterval(interval);
            window.localStorage.removeItem(`cad-active-job:${user.id}`);
            setStatus('error');
          }
        } catch (err: any) {
          console.error(err);
          if (err?.response?.status === 404) {
            clearInterval(interval);
            window.localStorage.removeItem(`cad-active-job:${user.id}`);
            const fallbackModelId = results?.model_id || results?.output_dir;
            if (fallbackModelId) {
              setAnalysisLoadError('重新解析工作狀態已因後端重啟失效，已回復載入原模型。');
              await loadExistingModel(fallbackModelId);
            } else {
              setStatus('error');
              setProgressMsg('伺服器已重新啟動，本次上傳解析作業已中斷，請重新上傳此 STEP 檔案。');
            }
          } else {
            consecutiveNetworkErrors += 1;
            if (consecutiveNetworkErrors >= 12) {
              clearInterval(interval);
              window.localStorage.removeItem(`cad-active-job:${user.id}`);
              setStatus('error');
              setProgressMsg('與伺服器連線中斷，上傳／解析狀態確認失敗，請檢查網路或重新整理後確認模型清單。');
            } else {
              setProgressMsg(`與伺服器連線暫時中斷，正在自動重新連線（第 ${consecutiveNetworkErrors} 次）…`);
            }
          }
        } finally {
          pollInFlight = false;
        }
      }, 1000);
    }
    return () => clearInterval(interval);
  }, [status, jobId, user.id, results?.model_id, results?.output_dir]);

  const fetchResults = async (id: string) => {
    try {
      const res = await axios.get(`${API_BASE}/api/results/${id}`);
      setResults(res.data);
      const initialPart = pickInitialPartId(res.data.tree, res.data.parts_map);
      if (initialPart) {
        setSelectedPart(initialPart);
      }
      setViewTab('smart_annotation');
      setCandidateEngine('v3_aag');
      setShowFeatureLayer(false);
      setCustomDrawingResult(null);
      setStatus('completed');
    } catch (err: any) {
      console.error(err);
      setStatus('error');
      setProgressMsg(`取得結果失敗: ${err.message || String(err)}`);
    }
  };

  const applyModelLocation = (data: any, location?: WorkspaceLocation) => {
    setResults(data);
    const defaultPart = pickInitialPartId(data.tree, data.parts_map);
    const partId =
      location?.partId && (isFullAssemblyPartId(location.partId) || data.parts_map?.[location.partId])
        ? location.partId
        : defaultPart;
    const isRestoredFullAssembly = isFullAssemblyPartId(partId);
    restoredDrawingRef.current = location?.drawing ? { partId, drawing: location.drawing } : null;
    setSelectedPart(partId);
    setViewTab(isRestoredFullAssembly ? 'smart_annotation' : (location?.viewTab || 'smart_annotation'));
    const restoredEngine: EngineId =
      !isRestoredFullAssembly && user.role === 'ADMIN' && (location?.engine === 'experimental_v026' || location?.engine === 'legacy_smart')
        ? location.engine
        : 'v3_aag';
    setCandidateEngine(restoredEngine);
    setCustomDrawingResult(location?.drawing || null);
    setStatus('completed');
  };

  const loadExistingModel = async (modelId: string, location?: WorkspaceLocation) => {
    try {
      setStatus('processing');
      setProgressMsg('載入模型資料中...');
      const res = await axios.get(`${API_BASE}/api/model/${encodeURIComponent(modelId)}`);
      applyModelLocation(res.data, location);
      return true;
    } catch (err) {
      console.error(err);
      setStatus('error');
      return false;
    }
  };

  const openAnnotationResult = async () => {
    if (!annotationTask?.result || isOpeningAnnotationResult) return;
    setIsOpeningAnnotationResult(true);
    try {
      const result = annotationTask.result;
      const engine = result.candidate_engine || 'legacy_smart';
      if ((results?.model_id || results?.output_dir) === annotationTask.model_id && selectedPart === annotationTask.part_id && candidateEngine === engine) {
        setCustomDrawingResult(result);
        setViewTab('smart_annotation');
        setShowFeatureLayer(false);
        return;
      }
      if (Array.isArray(result.annotation_settings) && result.annotation_settings.length) {
        saveAnnotationDraft(window.sessionStorage, annotationDraftKey(user.id, annotationTask.model_id, annotationTask.part_id, engine), draftFromRecords(result.annotation_settings));
      }
      await loadExistingModel(annotationTask.model_id, {
        modelId: annotationTask.model_id, partId: annotationTask.part_id,
        viewTab: 'smart_annotation', engine: result.candidate_engine || 'legacy_smart', drawing: result,
      });
    } finally { setIsOpeningAnnotationResult(false); }
  };

  const handleUpload = async (allowDuplicate = false) => {
    if (!file) return;
    setDuplicateUploadModal(null);
    setModelActionError(null);
    setStatus('uploading');
    const formData = new FormData();
    formData.append('file', file);
    if (uploadDisplayName.trim()) {
      formData.append('display_name', uploadDisplayName.trim());
    }
    if (allowDuplicate) {
      formData.append('allow_duplicate', 'true');
    }
    try {
      const res = await axios.post(`${API_BASE}/api/upload`, formData);
      setUploadDisplayName('');
      setJobId(res.data.job_id);
      setQueuePosition(res.data.queue_position || 0);
      setActiveJobFilename(file.name);
      window.localStorage.setItem(`cad-active-job:${user.id}`, res.data.job_id);
      setStatus('processing');
    } catch (err: any) {
      console.error(err);
      const detail = err?.response?.data?.detail;
      if (err?.response?.status === 409 && detail?.code === 'DUPLICATE_MODEL' && detail?.existing_model) {
        setStatus('idle');
        setDuplicateUploadModal({
          existing: detail.existing_model,
          message: detail.message || '系統中已存在完全相同的模型檔案',
        });
        return;
      }
      const activeJob = detail?.job;
      if (activeJob?.job_id) {
        setJobId(activeJob.job_id);
        setProgress(activeJob.progress || { current: 0, total: 0 });
        setProgressMsg(activeJob.message || '此帳號已有工作進行中');
        setQueuePosition(activeJob.queue_position || 0);
        setAnalysisWorkerLimit(activeJob.worker_limit || 1);
        setActiveJobFilename(activeJob.filename || '');
        setStatus('processing');
        return;
      }
      setStatus('error');
      setProgressMsg(`上傳失敗: ${detail?.message || detail || err.message || String(err)}`);
    }
  };

  const refreshModelsList = async () => {
    try {
      const res = await axios.get(`${API_BASE}/api/models`);
      setExistingModels(res.data.models || []);
    } catch (err) {
      console.error(err);
    }
  };

  const handleConfirmRenameModel = async (modelId: string) => {
    const clean = editingModelName.trim();
    if (!clean) {
      setModelActionError('模型名稱不可為空');
      return;
    }
    setModelActionBusyId(modelId);
    setModelActionError(null);
    try {
      await axios.patch(`${API_BASE}/api/models/${encodeURIComponent(modelId)}`, {
        display_name: clean,
      });
      setExistingModels((prev) =>
        prev.map((item) => (item.id === modelId ? { ...item, name: clean, display_name: clean } : item)),
      );
      setEditingModelId(null);
      setEditingModelName('');
    } catch (err: any) {
      setModelActionError(err?.response?.data?.detail || err?.message || '修改模型名稱失敗');
    } finally {
      setModelActionBusyId(null);
    }
  };

  const openDeleteModelDialog = async (model: { id: string; name: string }) => {
    setModelActionError(null);
    setDeleteModelModal({
      model,
      loadingImpact: true,
      impact: null,
      deleteDbRecords: false,
      includeCompanyDb: false,
      deleting: false,
    });
    try {
      const res = await axios.get(`${API_BASE}/api/models/${encodeURIComponent(model.id)}/db-impact`);
      const impact = res.data;
      setDeleteModelModal((prev) =>
        prev && prev.model.id === model.id
          ? {
              ...prev,
              loadingImpact: false,
              impact,
              deleteDbRecords: false,
              includeCompanyDb: false,
            }
          : prev,
      );
    } catch (err: any) {
      setDeleteModelModal((prev) =>
        prev && prev.model.id === model.id ? { ...prev, loadingImpact: false } : prev,
      );
      setModelActionError(err?.response?.data?.detail || '查詢資料庫關聯紀錄失敗，仍可刪除首頁模型檔');
    }
  };

  const handleConfirmDeleteModel = async () => {
    if (!deleteModelModal || deleteModelModal.deleting) return;
    const { model, deleteDbRecords, includeCompanyDb } = deleteModelModal;
    setDeleteModelModal((prev) => (prev ? { ...prev, deleting: true } : null));
    setModelActionError(null);
    try {
      await axios.delete(`${API_BASE}/api/models/${encodeURIComponent(model.id)}`, {
        params: {
          delete_db_records: deleteDbRecords,
          include_company_db: deleteDbRecords && includeCompanyDb,
        },
      });
      setExistingModels((prev) => prev.filter((item) => item.id !== model.id));
      setDeleteModelModal(null);
      void refreshModelsList();
    } catch (err: any) {
      setModelActionError(err?.response?.data?.detail || err?.message || '刪除模型失敗');
      setDeleteModelModal((prev) => (prev ? { ...prev, deleting: false } : null));
    }
  };

  const handleDiffUpload = async () => {
    if (!fileOld || !fileNew) return;
    setStatus('uploading');
    const formData = new FormData();
    formData.append('file_old', fileOld);
    formData.append('file_new', fileNew);
    try {
      const res = await axios.post(`${API_BASE}/api/compare`, formData);
      setJobId(res.data.job_id);
      setQueuePosition(res.data.queue_position || 0);
      setActiveJobFilename(`${fileOld.name} vs ${fileNew.name}`);
      window.localStorage.setItem(`cad-active-job:${user.id}`, res.data.job_id);
      setStatus('processing');
    } catch (err: any) {
      console.error(err);
      const activeJob = err?.response?.data?.detail?.job;
      if (activeJob?.job_id) {
        setJobId(activeJob.job_id);
        setProgress(activeJob.progress || { current: 0, total: 0 });
        setProgressMsg(activeJob.message || '此帳號已有工作進行中');
        setQueuePosition(activeJob.queue_position || 0);
        setAnalysisWorkerLimit(activeJob.worker_limit || 1);
        setActiveJobFilename(activeJob.filename || '');
        setStatus('processing');
        return;
      }
      setStatus('error');
      setProgressMsg(`比對上傳失敗: ${err?.response?.data?.detail?.message || err?.response?.data?.detail || err.message || String(err)}`);
    }
  };

  const renderWorkspace = () => {
  if (!workspaceRestored) return <div style={{ padding: 24, color: '#a3a3a3', background: '#171717', height: '100%' }}>正在恢復工作位置…</div>;
  // --- Initial Upload Page ---
  if (status === 'idle' || !status) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#0A0A0A', padding: 24, overflowY: 'auto' }}>
        {/* FORCECON Logo and DrawBridge Title */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: 40, margin: '0 auto 36px' }}>
          <ForceconMark size="lg" />
          <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
            <h1 style={{ fontSize: 28, fontWeight: 700, color: '#fff', margin: 0, letterSpacing: 0.6, lineHeight: 1.1 }}>DrawBridge</h1>
            <span style={{ fontSize: 12, color: '#a3a3a3', letterSpacing: 0.4 }}>FORCECON 智慧工程圖平台</span>
          </div>
        </div>

        {/* Upload Container */}
        <div style={{ maxWidth: 480, width: '100%', background: '#171717', padding: 32, borderRadius: 12, border: '1px solid #262626', boxShadow: '0 25px 50px rgba(0,0,0,0.5)', textAlign: 'center', margin: '0 auto' }}>
          <div style={{ width: 64, height: 64, background: 'rgba(59,130,246,0.1)', borderRadius: '50%', display: 'flex', alignItems: 'center', justifyContent: 'center', margin: '0 auto 20px' }}>
            <File color="#3B82F6" size={32} />
          </div>
          <h2 style={{ fontSize: 22, fontWeight: 700, margin: '0 0 8px', color: '#fff' }}>DrawBridge</h2>
          {user.role === 'ADMIN' && (
            <>
              <a
                href="/tolerance-audit-v2.html"
                style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, width: '100%', margin: '16px 0 8px', padding: '10px 14px', background: '#2563eb', border: '1px solid #2563eb', borderRadius: 6, color: '#fff', textDecoration: 'none', fontSize: 14, fontWeight: 600 }}
              >
                <Database size={17} />
                <span>公差提取視覺稽核 V2 [Archive]</span>
                <ExternalLink size={14} />
              </a>
              <a
                href="/tolerance-inspector.html"
                style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, width: '100%', margin: '0 0 20px', padding: '10px 14px', background: '#262626', border: '1px solid #444', borderRadius: 6, color: '#dbeafe', textDecoration: 'none', fontSize: 14, fontWeight: 600 }}
              >
                <Database size={17} />
                <span>公差案例檢視器 [Archive]</span>
                <span style={{ fontSize: 9, lineHeight: 1, padding: '3px 5px', borderRadius: 3, border: '1px solid #b45309', background: '#292117', color: '#fbbf24', letterSpacing: 0.6 }}>
                  ADMIN
                </span>
                <ExternalLink size={14} />
              </a>
            </>
          )}
          <a
            href="/bom/"
            target="_blank"
            rel="noopener"
            style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, width: '100%', boxSizing: 'border-box', margin: '16px 0 10px', padding: '10px 14px', background: '#262626', border: '1px solid #444', borderRadius: 6, color: '#dbeafe', textDecoration: 'none', fontSize: 14, fontWeight: 600 }}
          >
            <Database size={17} />
            <span>BOM 表</span>
            <ExternalLink size={14} />
          </a>
          <button
            type="button"
            onClick={() => setKbUploadOpen(true)}
            style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, width: '100%', boxSizing: 'border-box', margin: '0 0 20px', padding: '10px 14px', background: '#262626', border: '1px solid #444', borderRadius: 6, color: '#e5e5e5', fontSize: 14, fontWeight: 600, cursor: 'pointer' }}
          >
            <Upload size={16} color="#60a5fa" />
            <span>上傳公司參考資料（圖庫投稿）</span>
          </button>
          {/* Mode Toggle */}
          <div style={{ display: 'flex', background: '#222', borderRadius: 8, padding: 4, marginBottom: 24 }}>
            <button onClick={() => setUploadMode('single')} style={{ flex: 1, padding: '8px 0', borderRadius: 6, border: 'none', background: uploadMode === 'single' ? '#3B82F6' : 'transparent', color: uploadMode === 'single' ? '#fff' : '#888', fontWeight: 600, cursor: 'pointer', transition: 'all 0.2s' }}>單一模型轉換</button>
            <button onClick={() => setUploadMode('diff')} style={{ flex: 1, padding: '8px 0', borderRadius: 6, border: 'none', background: uploadMode === 'diff' ? '#3B82F6' : 'transparent', color: uploadMode === 'diff' ? '#fff' : '#888', fontWeight: 600, cursor: 'pointer', transition: 'all 0.2s' }}>新舊版本 3D 比對</button>
          </div>

          {uploadMode === 'single' ? (
            <>
              <p style={{ color: '#999', marginBottom: 32 }}>上傳 STEP 組合件模型，自動產出 2D 工程圖</p>
              <label style={{ display: 'block', width: '100%', border: '2px dashed #333', borderRadius: 8, padding: 28, cursor: 'pointer', marginBottom: 12, transition: 'border-color 0.2s', boxSizing: 'border-box' }}>
                <input
                  type="file"
                  style={{ display: 'none' }}
                  accept=".stp,.step"
                  onChange={(e) => {
                    const picked = e.target.files?.[0] || null;
                    setFile(picked);
                    if (picked && !uploadDisplayName.trim()) {
                      setUploadDisplayName(picked.name.replace(/\.(stp|step)$/i, ''));
                    }
                  }}
                />
                {file ? (
                  <span style={{ color: '#fff', fontWeight: 500 }}>{file.name}</span>
                ) : (
                  <span style={{ color: '#666' }}>點擊選擇 STEP 檔案</span>
                )}
              </label>

              {file && (
                <div style={{ textAlign: 'left', marginBottom: 14 }}>
                  <label style={{ display: 'block', fontSize: 11, color: '#a3a3a3', marginBottom: 5 }}>
                    自訂模型與圖面名稱（選填，預設使用檔名）
                  </label>
                  <input
                    type="text"
                    value={uploadDisplayName}
                    onChange={(e) => setUploadDisplayName(e.target.value)}
                    placeholder={file.name.replace(/\.(stp|step)$/i, '')}
                    maxLength={200}
                    style={{
                      width: '100%',
                      boxSizing: 'border-box',
                      padding: '8px 10px',
                      borderRadius: 6,
                      background: '#171717',
                      border: '1px solid #404040',
                      color: '#f5f5f5',
                      fontSize: 13,
                    }}
                  />
                </div>
              )}

              <button
                onClick={() => handleUpload(false)}
                disabled={!file}
                style={{ width: '100%', background: file ? '#2563eb' : '#333', color: '#fff', fontWeight: 500, padding: '12px 0', borderRadius: 8, border: 'none', cursor: file ? 'pointer' : 'not-allowed', fontSize: 15, marginBottom: 24 }}
              >
                上傳並處理新模型
              </button>
            </>
          ) : (
            <>
              <p style={{ color: '#999', marginBottom: 32 }}>上傳新舊版本的 STEP 模型，自動進行 3D 布林差異分析</p>
              <div style={{ display: 'flex', gap: 16, marginBottom: 16 }}>
                <label style={{ flex: 1, border: '2px dashed #333', borderRadius: 8, padding: '24px 16px', cursor: 'pointer', transition: 'border-color 0.2s' }}>
                  <div style={{ fontSize: 12, color: '#888', marginBottom: 8 }}>舊版模型 (Old)</div>
                  <input type="file" style={{ display: 'none' }} accept=".stp,.step" onChange={(e) => setFileOld(e.target.files?.[0] || null)} />
                  {fileOld ? <span style={{ color: '#fff', fontSize: 13, wordBreak: 'break-all' }}>{fileOld.name}</span> : <span style={{ color: '#666', fontSize: 13 }}>選擇 STEP</span>}
                </label>
                <label style={{ flex: 1, border: '2px dashed #333', borderRadius: 8, padding: '24px 16px', cursor: 'pointer', transition: 'border-color 0.2s' }}>
                  <div style={{ fontSize: 12, color: '#888', marginBottom: 8 }}>新版模型 (New)</div>
                  <input type="file" style={{ display: 'none' }} accept=".stp,.step" onChange={(e) => setFileNew(e.target.files?.[0] || null)} />
                  {fileNew ? <span style={{ color: '#fff', fontSize: 13, wordBreak: 'break-all' }}>{fileNew.name}</span> : <span style={{ color: '#666', fontSize: 13 }}>選擇 STEP</span>}
                </label>
              </div>

              <button
                onClick={handleDiffUpload}
                disabled={!fileOld || !fileNew}
                style={{ width: '100%', background: (fileOld && fileNew) ? '#3B82F6' : '#333', color: '#fff', fontWeight: 500, padding: '12px 0', borderRadius: 8, border: 'none', cursor: (fileOld && fileNew) ? 'pointer' : 'not-allowed', fontSize: 15, marginBottom: 24 }}
              >
                開始 3D 差異分析
              </button>
            </>
          )}

          {existingModels.length > 0 && (
            <div style={{ textAlign: 'left', borderTop: '1px solid #262626', paddingTop: 20 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
                <h3 style={{ fontSize: 12, fontWeight: 600, color: '#a3a3a3', margin: 0, textTransform: 'uppercase', letterSpacing: 1 }}>
                  直接載入已轉換的模型（{existingModels.length}）
                </h3>
              </div>
              {modelActionError && (
                <div style={{ marginBottom: 10, padding: '8px 10px', borderRadius: 6, background: '#2a1717', border: '1px solid #7f1d1d', color: '#fca5a5', fontSize: 12, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                  <span>{modelActionError}</span>
                  <button type="button" onClick={() => setModelActionError(null)} style={{ background: 'none', border: 'none', color: '#fca5a5', cursor: 'pointer', padding: 0 }}>
                    <X size={13} />
                  </button>
                </div>
              )}
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: 340, overflowY: 'auto', paddingRight: 2 }}>
                {existingModels.map((m: any) => {
                  const isEditing = editingModelId === m.id;
                  const isBusy = modelActionBusyId === m.id;
                  const thumbUrl = m.thumbnail_url ? `${API_BASE}${m.thumbnail_url}` : '';
                  const thumbBroken = Boolean(thumbBrokenIds[m.id]);
                  return (
                    <div
                      key={m.id}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 10,
                        padding: 8,
                        borderRadius: 6,
                        background: '#1c1c1c',
                        border: '1px solid #2e2e2e',
                      }}
                    >
                      <button
                        type="button"
                        title={thumbBroken ? '開啟模型' : '預覽模型外觀縮圖'}
                        onClick={() => {
                          if (!thumbBroken && thumbUrl) {
                            setPreviewThumbModal({ name: m.name, url: thumbUrl });
                          } else {
                            loadExistingModel(m.id);
                          }
                        }}
                        style={{
                          width: 72,
                          height: 50,
                          borderRadius: 4,
                          overflow: 'hidden',
                          background: '#14171c',
                          border: '1px solid #333333',
                          padding: 0,
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'center',
                          flexShrink: 0,
                          cursor: 'pointer',
                        }}
                      >
                        {thumbUrl && !thumbBroken ? (
                          <img
                            src={thumbUrl}
                            alt={m.name}
                            loading="lazy"
                            onError={() => setThumbBrokenIds((prev) => ({ ...prev, [m.id]: true }))}
                            style={{ width: '100%', height: '100%', objectFit: 'cover', display: 'block' }}
                          />
                        ) : (
                          <Folder color="#60a5fa" size={18} />
                        )}
                      </button>

                      <div style={{ flex: 1, minWidth: 0 }}>
                        {isEditing ? (
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                            <input
                              type="text"
                              autoFocus
                              value={editingModelName}
                              onChange={(e) => setEditingModelName(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === 'Enter') handleConfirmRenameModel(m.id);
                                if (e.key === 'Escape') {
                                  setEditingModelId(null);
                                  setEditingModelName('');
                                }
                              }}
                              maxLength={200}
                              style={{
                                flex: 1,
                                minWidth: 0,
                                padding: '5px 8px',
                                borderRadius: 4,
                                background: '#171717',
                                border: '1px solid #2563eb',
                                color: '#ffffff',
                                fontSize: 13,
                              }}
                            />
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => handleConfirmRenameModel(m.id)}
                              title="儲存名稱"
                              style={{ padding: '5px 7px', borderRadius: 4, background: '#2563eb', border: 'none', color: '#fff', cursor: 'pointer', display: 'flex', alignItems: 'center' }}
                            >
                              <Check size={14} />
                            </button>
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => {
                                setEditingModelId(null);
                                setEditingModelName('');
                              }}
                              title="取消"
                              style={{ padding: '5px 7px', borderRadius: 4, background: '#262626', border: '1px solid #404040', color: '#d4d4d4', cursor: 'pointer', display: 'flex', alignItems: 'center' }}
                            >
                              <X size={14} />
                            </button>
                          </div>
                        ) : (
                          <button
                            type="button"
                            onClick={() => loadExistingModel(m.id)}
                            style={{
                              width: '100%',
                              textAlign: 'left',
                              background: 'transparent',
                              border: 'none',
                              padding: '2px 0',
                              cursor: 'pointer',
                              display: 'flex',
                              flexDirection: 'column',
                              gap: 2,
                              minWidth: 0,
                            }}
                          >
                            <span style={{ color: '#f5f5f5', fontSize: 13, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {m.name}
                            </span>
                            <span style={{ color: '#737373', fontSize: 11, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {m.source_filename || m.raw_name || m.id}
                            </span>
                          </button>
                        )}
                      </div>

                      {!isEditing && (
                        <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexShrink: 0 }}>
                          {!thumbBroken && thumbUrl && (
                            <button
                              type="button"
                              title="放大預覽縮圖"
                              onClick={() => setPreviewThumbModal({ name: m.name, url: thumbUrl })}
                              style={{ padding: 6, borderRadius: 4, background: '#262626', border: '1px solid #333333', color: '#a3a3a3', cursor: 'pointer', display: 'flex', alignItems: 'center' }}
                            >
                              <Eye size={13} />
                            </button>
                          )}
                          <button
                            type="button"
                            title="修改模型名稱"
                            onClick={() => {
                              setEditingModelId(m.id);
                              setEditingModelName(m.name || '');
                              setModelActionError(null);
                            }}
                            style={{ padding: 6, borderRadius: 4, background: '#262626', border: '1px solid #333333', color: '#d4d4d4', cursor: 'pointer', display: 'flex', alignItems: 'center' }}
                          >
                            <Pencil size={13} />
                          </button>
                          <button
                            type="button"
                            title="刪除模型"
                            onClick={() => openDeleteModelDialog({ id: m.id, name: m.name })}
                            style={{ padding: 6, borderRadius: 4, background: '#262626', border: '1px solid #3f2222', color: '#f87171', cursor: 'pointer', display: 'flex', alignItems: 'center' }}
                          >
                            <Trash2 size={13} />
                          </button>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* Duplicate Upload Confirmation Modal */}
          {duplicateUploadModal && (
            <div style={{ position: 'fixed', inset: 0, zIndex: 1200, background: 'rgba(0,0,0,0.72)', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20 }}>
              <div style={{ width: '100%', maxWidth: 440, background: '#171717', border: '1px solid #333333', borderRadius: 8, padding: 20, textAlign: 'left', color: '#e5e5e5' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
                  <AlertTriangle size={18} color="#f59e0b" />
                  <h4 style={{ margin: 0, fontSize: 15, color: '#ffffff' }}>偵測到重複模型</h4>
                </div>
                <p style={{ margin: '0 0 12px', fontSize: 13, color: '#d4d4d4', lineHeight: 1.55 }}>
                  {duplicateUploadModal.message}。直接開啟既有模型可避免重複運算與浪費空間。
                </p>
                <div style={{ padding: '8px 10px', borderRadius: 4, background: '#262626', border: '1px solid #333333', fontSize: 12, color: '#a3a3a3', marginBottom: 16 }}>
                  既有模型：<strong style={{ color: '#f5f5f5' }}>{duplicateUploadModal.existing.name}</strong>
                </div>
                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                  <button
                    type="button"
                    onClick={() => setDuplicateUploadModal(null)}
                    style={{ padding: '7px 12px', borderRadius: 4, background: '#262626', border: '1px solid #404040', color: '#d4d4d4', fontSize: 12, cursor: 'pointer' }}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    onClick={() => handleUpload(true)}
                    style={{ padding: '7px 12px', borderRadius: 4, background: '#262626', border: '1px solid #525252', color: '#f5f5f5', fontSize: 12, cursor: 'pointer' }}
                  >
                    仍另存為新副本
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      const targetId = duplicateUploadModal.existing.id;
                      setDuplicateUploadModal(null);
                      setFile(null);
                      setUploadDisplayName('');
                      void loadExistingModel(targetId);
                    }}
                    style={{ padding: '7px 14px', borderRadius: 4, background: '#2563eb', border: 'none', color: '#ffffff', fontSize: 12, fontWeight: 600, cursor: 'pointer' }}
                  >
                    直接開啟既有模型
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* Model Delete + DB Impact Modal */}
          {deleteModelModal && (
            <div style={{ position: 'fixed', inset: 0, zIndex: 1200, background: 'rgba(0,0,0,0.72)', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20 }}>
              <div style={{ width: '100%', maxWidth: 460, background: '#171717', border: '1px solid #333333', borderRadius: 8, padding: 20, textAlign: 'left', color: '#e5e5e5' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
                  <Trash2 size={18} color="#f87171" />
                  <h4 style={{ margin: 0, fontSize: 15, color: '#ffffff' }}>刪除模型確認</h4>
                </div>
                <p style={{ margin: '0 0 12px', fontSize: 13, color: '#d4d4d4', lineHeight: 1.55 }}>
                  確定要從首頁刪除模型 <strong style={{ color: '#ffffff' }}>{deleteModelModal.model.name}</strong> 嗎？此操作將移除模型輸出與上傳檔案且無法復原。
                </p>

                {deleteModelModal.loadingImpact ? (
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '10px 12px', borderRadius: 4, background: '#262626', fontSize: 12, color: '#a3a3a3', marginBottom: 14 }}>
                    <Loader2 size={14} className="animate-spin" color="#60a5fa" />
                    <span>正在檢查資料庫中是否已有此模型的儲存紀錄...</span>
                  </div>
                ) : deleteModelModal.impact?.has_db_records ? (
                  <div style={{ padding: '10px 12px', borderRadius: 4, background: '#202020', border: '1px solid #333333', marginBottom: 14, display: 'flex', flexDirection: 'column', gap: 8 }}>
                    <div style={{ fontSize: 12, color: '#fbbf24', fontWeight: 600 }}>
                      偵測到資料庫中存有此模型的相關紀錄：
                    </div>
                    <div style={{ fontSize: 12, color: '#d4d4d4', lineHeight: 1.6 }}>
                      {deleteModelModal.impact.personal_snapshots > 0 && <div>· 個人／客戶參考庫圖面：{deleteModelModal.impact.personal_snapshots} 筆</div>}
                      {deleteModelModal.impact.personal_cases > 0 && <div>· 個人公差學習案例：{deleteModelModal.impact.personal_cases} 筆</div>}
                      {deleteModelModal.impact.render_history > 0 && <div>· 出圖歷史快取紀錄：{deleteModelModal.impact.render_history} 筆</div>}
                      {deleteModelModal.impact.company_snapshots > 0 && <div>· 公司共用參考庫圖面：{deleteModelModal.impact.company_snapshots} 筆</div>}
                    </div>
                    <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12, color: '#f5f5f5', cursor: 'pointer', paddingTop: 4 }}>
                      <input
                        type="checkbox"
                        checked={deleteModelModal.deleteDbRecords}
                        onChange={(e) =>
                          setDeleteModelModal((prev) => (prev ? { ...prev, deleteDbRecords: e.target.checked } : null))
                        }
                      />
                      <span>同時刪除資料庫中此模型的儲存紀錄（預設保留供未來參考）</span>
                    </label>
                    {deleteModelModal.deleteDbRecords && deleteModelModal.impact.company_snapshots > 0 && (
                      deleteModelModal.impact.can_delete_company_db ? (
                        <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12, color: '#fca5a5', cursor: 'pointer', paddingLeft: 20 }}>
                          <input
                            type="checkbox"
                            checked={deleteModelModal.includeCompanyDb}
                            onChange={(e) =>
                              setDeleteModelModal((prev) => (prev ? { ...prev, includeCompanyDb: e.target.checked } : null))
                            }
                          />
                          <span>連同公司共用參考庫紀錄一併刪除（管理員權限）</span>
                        </label>
                      ) : (
                        <div style={{ fontSize: 11, color: '#a3a3a3', paddingLeft: 20 }}>
                          註：公司共用參考庫紀錄受保護，將維持保留。
                        </div>
                      )
                    )}
                  </div>
                ) : (
                  <div style={{ padding: '8px 10px', borderRadius: 4, background: '#262626', fontSize: 12, color: '#a3a3a3', marginBottom: 14 }}>
                    資料庫中未發現此模型的額外儲存紀錄。
                  </div>
                )}

                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                  <button
                    type="button"
                    disabled={deleteModelModal.deleting}
                    onClick={() => setDeleteModelModal(null)}
                    style={{ padding: '7px 12px', borderRadius: 4, background: '#262626', border: '1px solid #404040', color: '#d4d4d4', fontSize: 12, cursor: 'pointer' }}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    disabled={deleteModelModal.loadingImpact || deleteModelModal.deleting}
                    onClick={handleConfirmDeleteModel}
                    style={{ padding: '7px 14px', borderRadius: 4, background: '#b91c1c', border: 'none', color: '#ffffff', fontSize: 12, fontWeight: 600, cursor: 'pointer', opacity: deleteModelModal.deleting ? 0.65 : 1 }}
                  >
                    {deleteModelModal.deleting ? '刪除中...' : '確認刪除'}
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* Thumbnail Enlarged Preview Modal */}
          {previewThumbModal && (
            <div
              onClick={() => setPreviewThumbModal(null)}
              style={{ position: 'fixed', inset: 0, zIndex: 1200, background: 'rgba(0,0,0,0.78)', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 24 }}
            >
              <div
                onClick={(e) => e.stopPropagation()}
                style={{ background: '#171717', border: '1px solid #333333', borderRadius: 8, padding: 14, maxWidth: 520, width: '100%' }}
              >
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
                  <strong style={{ fontSize: 13, color: '#f5f5f5', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {previewThumbModal.name}
                  </strong>
                  <button type="button" onClick={() => setPreviewThumbModal(null)} style={{ background: 'none', border: 'none', color: '#a3a3a3', cursor: 'pointer' }}>
                    <X size={15} />
                  </button>
                </div>
                <img
                  src={previewThumbModal.url}
                  alt={previewThumbModal.name}
                  style={{ width: '100%', borderRadius: 4, border: '1px solid #262626', display: 'block', background: '#14171c' }}
                />
              </div>
            </div>
          )}

          {user.role === 'ADMIN' && exampleTree && (
            <div style={{ textAlign: 'left', borderTop: '1px solid #262626', paddingTop: 24, marginTop: 16 }}>
              <h3 style={{ fontSize: 12, fontWeight: 600, color: '#666', marginBottom: 12, textTransform: 'uppercase', letterSpacing: 1 }}>
                <BookOpen size={14} style={{ display: 'inline', marginRight: 6, verticalAlign: 'middle' }} />
                公司範例圖 (Reference)
              </h3>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 4, maxHeight: 300, overflowY: 'auto', background: '#111', padding: 8, borderRadius: 8, border: '1px solid #2d2d4a' }}>
                <ExampleTreeNode 
                  node={exampleTree} 
                  onSelect={(node: any) => { setSelectedExample(node); setViewerTitle('公司範例圖'); setStatus('viewing_example'); }} 
                  selectedExample={selectedExample} 
                />
              </div>
            </div>
          )}

          {user.role === 'ADMIN' && processedTree && (
            <div style={{ textAlign: 'left', borderTop: '1px solid #262626', paddingTop: 24, marginTop: 16 }}>
              <h3 style={{ fontSize: 12, fontWeight: 600, color: '#666', marginBottom: 12, textTransform: 'uppercase', letterSpacing: 1 }}>
                <Folder size={14} style={{ display: 'inline', marginRight: 6, verticalAlign: 'middle' }} />
                已批次處理 FAN 20260625
              </h3>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 4, maxHeight: 300, overflowY: 'auto', background: '#111', padding: 8, borderRadius: 8, border: '1px solid #1f3b2f' }}>
                <ExampleTreeNode
                  node={processedTree}
                  onSelect={(node: any) => { setSelectedExample(node); setViewerTitle('FAN 20260625 已處理工程圖'); setStatus('viewing_example'); }}
                  selectedExample={selectedExample}
                />
              </div>
            </div>
          )}
        </div>
      </div>
    );
  }

  // --- Example PDF Viewer ---
  if (status === 'viewing_example' && selectedExample) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#0A0A0A', color: '#fff' }}>
        <header style={{ height: 56, borderBottom: '1px solid #262626', background: '#171717', display: 'flex', alignItems: 'center', padding: '0 16px', justifyContent: 'space-between', flexShrink: 0 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
            <button
              onClick={resetToHome}
              style={{ display: 'flex', alignItems: 'center', gap: 4, padding: '6px 12px', background: '#333', border: 'none', borderRadius: 6, color: '#fff', cursor: 'pointer', fontSize: 13 }}
            >
              <ArrowLeft size={16} /> 返回
            </button>
            <BookOpen size={18} color="#a78bfa" />
            <span style={{ fontWeight: 600, fontSize: 16 }}>{viewerTitle}</span>
          </div>
          <span style={{ fontSize: 14, color: '#aaa' }}>{selectedExample.display_name}</span>
        </header>
        <div style={{ display: 'flex', flex: 1, overflow: 'hidden' }}>
          {/* Left: Example list */}
          <div style={{ width: 340, borderRight: '1px solid #262626', background: '#111', display: 'flex', flexDirection: 'column' }}>
            <div style={{ padding: 12, borderBottom: '1px solid #262626', fontSize: 11, fontWeight: 600, color: '#555', textTransform: 'uppercase', letterSpacing: 1 }}>
              圖面目錄
            </div>
            <div style={{ flex: 1, overflowY: 'auto', padding: 8 }}>
              {exampleTree && (
                <ExampleTreeNode 
                  node={viewerTitle.includes('FAN 20260625') ? processedTree : exampleTree} 
                  onSelect={(node: any) => setSelectedExample(node)} 
                  selectedExample={selectedExample} 
                />
              )}
            </div>
          </div>
          {/* Right: PDF/SVG Viewer */}
          <div style={{ flex: 1, display: 'flex', background: '#111', position: 'relative' }}>
            {/* Zoom Controls */}
            {selectedExample.url.endsWith('.svg') && (
              <div style={{ position: 'absolute', right: 20, top: 20, zIndex: 10, display: 'flex', gap: 8, background: '#222', padding: 8, borderRadius: 8, boxShadow: '0 4px 12px rgba(0,0,0,0.5)' }}>
                <button onClick={() => setZoom(z => z + 0.2)} style={{ background: '#333', border: 'none', color: '#fff', borderRadius: 4, width: 32, height: 32, display: 'flex', alignItems: 'center', justifyContent: 'center', cursor: 'pointer' }}><ZoomIn size={16} /></button>
                <button onClick={() => setZoom(1)} style={{ background: '#333', border: 'none', color: '#fff', borderRadius: 4, width: 32, height: 32, display: 'flex', alignItems: 'center', justifyContent: 'center', cursor: 'pointer', fontSize: 12, fontWeight: 'bold' }}>1x</button>
                <button onClick={() => setZoom(z => Math.max(0.2, z - 0.2))} style={{ background: '#333', border: 'none', color: '#fff', borderRadius: 4, width: 32, height: 32, display: 'flex', alignItems: 'center', justifyContent: 'center', cursor: 'pointer' }}><ZoomOut size={16} /></button>
              </div>
            )}
            
            <div style={{ flex: 1, overflow: 'auto', display: 'flex', alignItems: 'flex-start', justifyContent: 'flex-start', padding: 24 }}>
              {selectedExample.url.endsWith('.svg') ? (
                <img
                  key={selectedExample.filename}
                  src={`${API_BASE}${selectedExample.url}`}
                  alt="Example SVG"
                  style={{ 
                    width: `${100 * zoom}%`, 
                    minWidth: 400,
                    maxWidth: 'none',
                    height: 'auto',
                    flexShrink: 0,
                    margin: 'auto',
                    transition: 'width 0.2s cubic-bezier(0.25, 0.8, 0.25, 1)', 
                    objectFit: 'contain',
                    background: '#fff', // White background for SVG transparency
                    boxShadow: '0 10px 40px rgba(0,0,0,0.3)',
                    borderRadius: 4
                  }}
                />
              ) : selectedExample.url.endsWith('.dxf') ? (
                <div style={{ width: '100%', height: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', color: '#ccc' }}>
                  <div style={{ maxWidth: 420, textAlign: 'center', background: '#171717', border: '1px solid #333', borderRadius: 8, padding: 24 }}>
                    <FileText size={40} color="#60a5fa" style={{ marginBottom: 12 }} />
                    <div style={{ fontSize: 16, fontWeight: 700, marginBottom: 8 }}>{selectedExample.filename}</div>
                    <div style={{ fontSize: 13, color: '#888', lineHeight: 1.5, marginBottom: 18 }}>DXF 已保留原資料夾結構，可用 CAD/ODA Viewer 開啟。</div>
                    <a href={`${API_BASE}${selectedExample.url}`} target="_blank" style={{ display: 'inline-flex', padding: '8px 14px', background: '#3B82F6', color: '#fff', borderRadius: 6, textDecoration: 'none', fontSize: 13 }}>開啟 / 下載 DXF</a>
                  </div>
                </div>
              ) : (
                <iframe
                  key={selectedExample.filename}
                  src={`${API_BASE}${selectedExample.url}#view=FitH`}
                  title="Example PDF"
                  style={{ width: '100%', height: '100%', border: 'none' }}
                />
              )}
            </div>
          </div>
        </div>
      </div>
    );
  }

  // --- Processing Page ---
  if (status === 'uploading' || status === 'processing') {
    const percent = progress.total > 0 ? Math.round((progress.current / progress.total) * 100) : 0;
    const isUploadQueued = status === 'processing' && queuePosition > 0;
    return (
      <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', height: '100%', background: '#0A0A0A', padding: 20 }}>
        <div style={{ maxWidth: 480, width: '100%', background: '#171717', padding: 28, borderRadius: 8, border: `1px solid ${isUploadQueued ? '#a16207' : '#262626'}`, boxShadow: '0 25px 50px rgba(0,0,0,0.55)', textAlign: 'left' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 16 }}>
            <Loader2 size={28} color={isUploadQueued ? '#f59e0b' : '#2563eb'} style={{ flexShrink: 0, animation: 'spin 1s linear infinite' }} />
            <div style={{ minWidth: 0 }}>
              <h2 style={{ fontSize: 17, fontWeight: 700, margin: 0, color: '#f5f5f5' }}>
                {status === 'uploading' ? '正在上傳 3D STEP 模型...' : isUploadQueued ? '模型排隊等待分析算力中...' : '3D STEP 拆件與模型建檔中...'}
              </h2>
              <div style={{ fontSize: 12, color: '#a3a3a3', marginTop: 3, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {activeJobFilename || file?.name || '未命名 STEP 模型'}
              </div>
            </div>
          </div>

          <div
            style={{
              padding: '9px 12px',
              marginBottom: 14,
              borderRadius: 5,
              background: isUploadQueued ? '#262112' : '#111827',
              border: `1px solid ${isUploadQueued ? '#a16207' : '#2563eb'}`,
              color: isUploadQueued ? '#fde68a' : '#bfdbfe',
              fontSize: 12,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 10,
            }}
          >
            <span style={{ fontWeight: 600 }}>
              {status === 'uploading'
                ? '傳輸 STEP 檔案至伺服器並檢核雜湊指紋...'
                : isUploadQueued
                  ? `伺服器排隊中：第 ${queuePosition} 位（待前序任務釋放自動遞補）`
                  : (progressMsg || '已取得伺服器算力，正在拆解幾何與產生縮圖...')}
            </span>
            <span style={{ fontSize: 11, color: '#a3a3a3', whiteSpace: 'nowrap' }}>
              Worker 上限 {analysisWorkerLimit}
            </span>
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginBottom: 14, fontSize: 12 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '6px 9px', background: '#121212', border: `1px solid ${status === 'processing' ? '#15803d' : '#2563eb'}`, borderRadius: 4, color: status === 'processing' ? '#86efac' : '#e5e5e5' }}>
              <span style={{ fontWeight: 700 }}>{status === 'processing' ? '✓' : '1.'}</span>
              <span>上傳 STEP 檔案與指紋檢核</span>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '6px 9px', background: '#121212', border: `1px solid ${status === 'uploading' ? '#262626' : isUploadQueued ? '#a16207' : '#15803d'}`, borderRadius: 4, color: status === 'uploading' ? '#737373' : isUploadQueued ? '#fde68a' : '#86efac' }}>
              <span style={{ fontWeight: 700 }}>{status === 'processing' && !isUploadQueued ? '✓' : '2.'}</span>
              <span>{isUploadQueued ? `排隊等待伺服器分析席次（第 ${queuePosition} 位）` : '取得伺服器分析席次'}</span>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '6px 9px', background: '#121212', border: `1px solid ${status === 'processing' && !isUploadQueued ? '#2563eb' : '#262626'}`, borderRadius: 4, color: status === 'processing' && !isUploadQueued ? '#bfdbfe' : '#737373' }}>
              <span style={{ fontWeight: 700 }}>3.</span>
              <span>3D 零件樹拆解、STL 網格與縮圖建檔（{progress.total > 0 ? `${progress.current}/${progress.total}` : `${percent}%`}）</span>
            </div>
          </div>

          <div style={{ width: '100%', background: '#262626', borderRadius: 4, height: 8, marginBottom: 8, overflow: 'hidden' }}>
            <div style={{ 
              backgroundColor: '#3B82F6', 
              height: 12, 
              borderRadius: 999, 
              transition: 'width 0.3s', 
              width: `${Math.max(2, percent)}%`
            }} />
          </div>
          <p style={{ fontSize: 12, color: '#888', minHeight: 18, margin: '4px 0 0' }}>{progressMsg}{dots}</p>
          {logs.length > 0 && (
            <div style={{ marginTop: 14, textAlign: 'left', background: '#0a0a0a', border: '1px solid #2b2b2b', borderRadius: 6, padding: 10, height: 120, overflowY: 'auto', fontSize: 11, color: '#a3a3a3', fontFamily: 'monospace' }}>
              {logs.map((log, idx) => (
                <div key={idx} style={{ marginBottom: 3 }}>
                  <span style={{ color: '#60a5fa', marginRight: 6 }}>[{new Date().toLocaleTimeString()}]</span>
                  {log}
                </div>
              ))}
              {status === 'processing' && (
                <div style={{ animation: 'pulse 1.5s infinite', color: '#666', marginTop: 4 }}>_</div>
              )}
            </div>
          )}
        </div>
        <div style={{ position: 'fixed', right: 18, bottom: 18, width: 340, maxWidth: 'calc(100vw - 36px)', padding: 13, background: '#171717', border: `1px solid ${isUploadQueued ? '#a16207' : '#2563eb'}`, borderRadius: 6, color: '#e5e5e5', boxShadow: '0 12px 28px rgba(0,0,0,.55)', textAlign: 'left' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, marginBottom: 6 }}>
            <span style={{ color: isUploadQueued ? '#fde68a' : '#93c5fd', fontWeight: 700, fontSize: 12 }}>
              STEP 模型上傳與建檔佇列
            </span>
            <span style={{ fontSize: 10, fontWeight: 700, padding: '2px 7px', borderRadius: 4, background: isUploadQueued ? '#451a03' : '#172554', border: `1px solid ${isUploadQueued ? '#d97706' : '#2563eb'}`, color: isUploadQueued ? '#fde68a' : '#bfdbfe' }}>
              {status === 'uploading' ? '檔案上傳中' : isUploadQueued ? `排隊中 #${queuePosition}` : '執行中'}
            </span>
          </div>
          <div style={{ fontSize: 12, color: '#f5f5f5', fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {activeJobFilename || file?.name || '未命名 STEP'}
          </div>
          <div style={{ color: isUploadQueued ? '#fbbf24' : '#a3a3a3', fontSize: 11, marginTop: 5, display: 'flex', justifyContent: 'space-between', gap: 8 }}>
            <span>
              {status === 'uploading'
                ? '傳送模型至伺服器...'
                : isUploadQueued
                  ? `等待順位：第 ${queuePosition} 位`
                  : `拆件進度 ${progress.current}/${progress.total || '-'}`}
            </span>
            <span style={{ color: '#737373' }}>Worker 上限 {analysisWorkerLimit}</span>
          </div>
        </div>
        <style>{`
          @keyframes spin { to { transform: rotate(360deg); } }
          @keyframes progress-stripes { from { background-position: 1.5rem 0; } to { background-position: 0 0; } }
          @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0; } 100% { opacity: 1; } }
        `}</style>
      </div>
    );
  }

  // --- Error State ---
  if (status === 'error') {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', height: '100%', background: '#0A0A0A', color: '#fff' }}>
        <div style={{ maxWidth: 440, width: '100%', background: '#171717', padding: 32, borderRadius: 12, border: '1px solid #ef4444', boxShadow: '0 25px 50px rgba(239,68,68,0.1)', textAlign: 'center' }}>
          <AlertTriangle size={48} color="#ef4444" style={{ display: 'block', margin: '0 auto 24px' }} />
          <h2 style={{ fontSize: 20, fontWeight: 700, marginBottom: 16 }}>處理發生錯誤</h2>
          <p style={{ fontSize: 14, color: '#aaa', marginBottom: 24, minHeight: 40 }}>{progressMsg}</p>
          <button 
            onClick={resetToHome}
            style={{ width: '100%', background: '#ef4444', color: '#fff', fontWeight: 500, padding: '10px 0', borderRadius: 8, border: 'none', cursor: 'pointer', fontSize: 14 }}
          >
            返回首頁
          </button>
        </div>
      </div>
    );
  }

  // --- Diff Result State (V2 B-Rep Face-Level + Assembly 3D Version Diff Workbench) ---
  if (results?.diff_result) {
    return (
      <ModelDiffWorkbench
        apiBase={API_BASE}
        filename={results.filename || `${fileOld?.name || '舊版'} vs ${fileNew?.name || '新版'}`}
        diffId={results.output_dir || undefined}
        diffUrls={results.diff_result}
        stats={results.stats || null}
        comparisonBasis={results.comparison_basis || null}
        durationMs={typeof results.duration_ms === 'number' ? results.duration_ms : null}
        partsDiff={results.parts_diff || []}
        diffRegions={results.diff_regions || []}
        reports={results.reports || null}
        treeOld={results.tree_old}
        treeNew={results.tree_new}
        onBackHome={resetToHome}
      />
    );
  }

  // --- Completed State ---
  const partsMap: Record<string, any> = results?.parts_map || {};
  const distinctPartKeys = Object.keys(partsMap).filter((k) => !isFullAssemblyPartId(k));
  const isMultiPartAssembly = distinctPartKeys.length > 1;
  const isFullAssemblySelected = isFullAssemblyPartId(selectedPart);
  const fullAssemblyDisplayName = results?.display_name || results?.tree?.name || results?.model_id || 'Assembly';
  const handleSelectFullAssembly = (options?: { force?: boolean }) => {
    if (isAnyV3RenderLocked && !options?.force) return;
    setSelectedPart(FULL_ASSEMBLY_PART_ID);
    setCandidateEngine('v3_aag');
    setViewTab('smart_annotation');
    setShowFeatureLayer(false);
    setCustomDrawingResult(null);
  };
  const handleSelectTreePart = (partPrefix: string) => {
    if (isAnyV3RenderLocked || !partPrefix) return;
    if (isFullAssemblyPartId(partPrefix)) {
      handleSelectFullAssembly();
      return;
    }
    setSelectedPart(partPrefix);
  };
  const currentPartData = selectedPart && !isFullAssemblySelected ? partsMap[selectedPart] : null;

  // Determine the STL URL for the currently selected part
  const currentStlUrl = currentPartData?.stl ? `${API_BASE}${currentPartData.stl}` : null;
  const candidateGeometryReady = candidateRules.some((rule: any) => {
    const geometry = rule?.display_geometry || rule?.geometry;
    return !!geometry && (
      (geometry.kind === 'linear_span' && Array.isArray(geometry.start) && Array.isArray(geometry.end)) ||
      (geometry.kind === 'point_set' && Array.isArray(geometry.points)) ||
      (Array.isArray(geometry.center) && geometry.center.length >= 3) ||
      (Array.isArray(geometry.point) && geometry.point.length >= 3) ||
      (Array.isArray(geometry.mid_point) && geometry.mid_point.length >= 3) ||
      typeof geometry.position === 'number'
    );
  });
  const smartFeatureRecords = candidateGeometryReady ? candidateRules : featureRecords;
  const smartSelectedFeatureIds = candidateGeometryReady ? selectedRuleIds : selectedFeatureIds;
  const currentDrawingUrl = currentPartData?.pdf || currentPartData?.svg || currentPartData?.png;
  const frontViewUrl = currentPartData?.front_pdf || currentPartData?.front_svg;
  const backViewUrl = currentPartData?.back_pdf || currentPartData?.back_svg;
  const topViewUrl = currentPartData?.top_pdf || currentPartData?.top_svg;
  const rightViewUrl = currentPartData?.right_pdf || currentPartData?.right_svg;
  const leftViewUrl = currentPartData?.left_pdf || currentPartData?.left_svg;
  const featureLayerUrl = currentPartData?.features_pdf || currentPartData?.features_svg;
  const activeDrawingUrl = showFeatureLayer && featureLayerUrl ? featureLayerUrl : currentDrawingUrl;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#0A0A0A', color: '#fff' }}>
      {/* Header */}
      <header style={{ height: 56, borderBottom: '1px solid #262626', background: '#171717', display: 'flex', alignItems: 'center', padding: '0 16px', justifyContent: 'space-between', flexShrink: 0 }}>
        <div 
          onClick={resetToHome}
          style={{ display: 'flex', alignItems: 'center', gap: 10, cursor: 'pointer', opacity: 0.95, transition: 'opacity 0.2s' }}
          onMouseEnter={(e) => { (e.currentTarget as HTMLDivElement).style.opacity = '1'; }}
          onMouseLeave={(e) => { (e.currentTarget as HTMLDivElement).style.opacity = '0.95'; }}
        >
          <ForceconMark size="sm" />
          <span style={{ fontWeight: 700, fontSize: 18, letterSpacing: 0.6 }}>DrawBridge</span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, color: '#888' }}>
          <CheckCircle size={16} color="#22c55e" />
          <span>處理完成 ({distinctPartKeys.length || Object.keys(partsMap).length} 零件)</span>
          <a href={`/bom/?model=${encodeURIComponent(results?.model_id || results?.output_dir || '')}`} target="_blank" rel="noopener" style={{ display: 'flex', alignItems: 'center', gap: 4, marginLeft: 16, padding: '6px 12px', background: '#333', borderRadius: 4, color: '#fff', textDecoration: 'none', fontSize: 13 }}>
            <Database size={14} /> BOM 表
          </a>
          <button onClick={resetToHome} style={{ display: 'flex', alignItems: 'center', gap: 4, marginLeft: 16, padding: '6px 12px', background: '#333', border: 'none', borderRadius: 4, color: '#fff', cursor: 'pointer', fontSize: 13, transition: 'background 0.2s' }} onMouseEnter={(e) => { (e.currentTarget as HTMLButtonElement).style.background = '#444'; }} onMouseLeave={(e) => { (e.currentTarget as HTMLButtonElement).style.background = '#333'; }}>
            <Home size={14} /> 返回首頁
          </button>
        </div>
      </header>

      {/* Main Workspace */}
      <div style={{ display: 'flex', flex: 1, overflow: 'hidden' }}>

        {/* Left Panel: Tree View */}
        <div style={{ width: sidebarWidth, minWidth: 200, flexShrink: 0, background: '#111', display: 'flex', flexDirection: 'column' }}>
          <div style={{ padding: 12, borderBottom: '1px solid #262626', fontSize: 11, fontWeight: 600, color: '#555', textTransform: 'uppercase', letterSpacing: 1 }}>
            模型目錄
          </div>
          <div style={{ flex: 1, overflowY: 'auto', overflowX: 'hidden', padding: 8 }}>
            {isAnyV3RenderLocked && (
              <div
                role="status"
                title={v3BusyLabel || v3QueueJob?.message || '解析與繪圖中，暫時鎖定切換...'}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 7,
                  padding: '6px 9px',
                  marginBottom: 8,
                  borderRadius: 4,
                  background: '#172554',
                  border: '1px solid #2563eb',
                  color: '#bfdbfe',
                  fontSize: 11,
                  fontWeight: 600,
                  lineHeight: 1.35,
                }}
              >
                <Loader2 size={13} color="#60a5fa" className="animate-spin" style={{ flexShrink: 0 }} />
                <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {v3BusyLabel || v3QueueJob?.message || '排隊／繪圖中，暫時鎖定切換...'}
                </span>
              </div>
            )}
            <div style={{ cursor: isAnyV3RenderLocked ? 'not-allowed' : 'default' }}>
              {isMultiPartAssembly && (
                <button
                  type="button"
                  disabled={isAnyV3RenderLocked}
                  onClick={() => handleSelectFullAssembly()}
                  title={`[完整組合件] ${fullAssemblyDisplayName}`}
                  style={{
                    width: '100%',
                    display: 'flex',
                    alignItems: 'center',
                    gap: 8,
                    padding: '6px 8px',
                    marginBottom: 6,
                    borderRadius: 4,
                    fontSize: 13,
                    fontWeight: 600,
                    textAlign: 'left',
                    cursor: isAnyV3RenderLocked ? 'not-allowed' : 'pointer',
                    opacity: isAnyV3RenderLocked ? 0.65 : 1,
                    pointerEvents: isAnyV3RenderLocked ? 'none' : 'auto',
                    background: isFullAssemblySelected ? '#2563eb' : '#171717',
                    color: isFullAssemblySelected ? '#ffffff' : '#e5e5e5',
                    border: `1px solid ${isFullAssemblySelected ? '#2563eb' : '#262626'}`,
                    boxSizing: 'border-box',
                  }}
                >
                  <Layers
                    size={15}
                    style={{ flexShrink: 0, color: isFullAssemblySelected ? '#ffffff' : '#3b82f6' }}
                  />
                  <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', flex: 1 }}>
                    [完整組合件] {fullAssemblyDisplayName}
                  </span>
                </button>
              )}
              {results?.tree && (
                <div
                  style={{
                    opacity: isAnyV3RenderLocked ? 0.65 : 1,
                    pointerEvents: isAnyV3RenderLocked ? 'none' : 'auto',
                  }}
                >
                  <TreeNode
                    node={results.tree}
                    onSelect={handleSelectTreePart}
                    selectedPart={selectedPart}
                    disabled={isAnyV3RenderLocked}
                  />
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Resizer Handle */}
        <div 
          onMouseDown={startResizing}
          style={{ width: 4, background: '#262626', cursor: 'col-resize', zIndex: 10, transition: 'background 0.2s' }}
          onMouseEnter={(e) => { (e.currentTarget as HTMLDivElement).style.background = '#3B82F6'; }}
          onMouseLeave={(e) => { (e.currentTarget as HTMLDivElement).style.background = '#262626'; }}
        />

        {/* Center + Right Workspace: V3 AAG Full Workbench OR Legacy/Archive Panels */}
        {(viewTab === 'smart_annotation' && candidateEngine === 'v3_aag') || isFullAssemblySelected ? (
          <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', background: '#0A0A0A', overflow: 'hidden' }}>
            <div style={{ height: 44, borderBottom: '1px solid #262626', background: '#171717', display: 'flex', alignItems: 'center', padding: '0 16px', justifyContent: 'space-between', flexShrink: 0 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Layers size={15} color="#2563eb" />
                <span style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                  智慧特徵標註 · V5.8 AAG 引擎（最新版）
                </span>
              </div>
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                {currentDrawingUrl && (
                  <button
                    type="button"
                    onClick={() => { setViewTab('main'); setShowFeatureLayer(false); }}
                    style={{ fontSize: 12, padding: '3px 10px', background: '#262626', border: 'none', borderRadius: 4, color: '#fff', cursor: 'pointer', fontWeight: 500 }}
                  >
                    合圖
                  </button>
                )}
                {featureLayerUrl && (
                  <button
                    type="button"
                    onClick={() => { setViewTab('features3d'); setShowFeatureLayer(true); }}
                    style={{ fontSize: 12, padding: '3px 10px', background: '#262626', border: 'none', borderRadius: 4, color: '#fff', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4, fontWeight: 500 }}
                  >
                    <Layers size={13} />
                    <span>特徵圖層 (3D)</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => { setViewTab('smart_annotation'); setShowFeatureLayer(false); }}
                  style={{ fontSize: 12, padding: '3px 10px', background: '#2563eb', border: 'none', borderRadius: 4, color: '#fff', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4, fontWeight: 700 }}
                >
                  <Wand2 size={13} />
                  <span>智慧特徵標註</span>
                </button>
              </div>
            </div>
            <V3AagWorkbenchPanel
              modelId={results?.model_id || results?.output_dir || jobId || ''}
              partId={selectedPart || ''}
              partName={isFullAssemblySelected ? fullAssemblyDisplayName : (selectedPart || '')}
              isAdmin={user.role === 'ADMIN'}
              candidateEngine={candidateEngine}
              onSelectEngine={(eid) => {
                if (isFullAssemblySelected && eid !== 'v3_aag') return;
                setCandidateEngine(eid);
                setSelectedRuleIds(new Set());
                setCustomDrawingResult(null);
                if (eid !== 'experimental_v026') setIncludeHalfSection(false);
              }}
              onReanalyzeWholeModel={reanalyzeWholeModel}
              isSubmittingModelReanalysis={isSubmittingModelReanalysis}
              hasMultiPartAssembly={isMultiPartAssembly}
              onSelectFullAssembly={() => handleSelectFullAssembly()}
              onSwitchToFullAssembly={handleSelectFullAssembly}
              onBusyStateChange={handleV3BusyStateChange}
            />
          </div>
        ) : (
        <>
        {/* Center Panel: 2D Viewer OR 3D Feature Space OR Smart Annotation Studio */}
        <div style={{ flex: 1, display: 'flex', flexDirection: 'column', background: '#0A0A0A', borderRight: '1px solid #262626' }}>
          <div style={{ height: 44, borderBottom: '1px solid #262626', background: '#171717', display: 'flex', alignItems: 'center', padding: '0 16px', justifyContent: 'space-between' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              {viewTab === 'smart_annotation' ? (
                <>
                  <Layers size={15} color="#3b82f6" />
                  <span style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                    智慧特徵標註 (Smart Annotation)
                  </span>
                </>
              ) : viewTab === 'features3d' ? (
                <>
                  <Layers size={15} color="#06b6d4" />
                  <span style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>3D 特徵圖層 (3D Feature Layer)</span>
                </>
              ) : (
                <span style={{ fontSize: 13, fontWeight: 500, color: '#f5f5f5' }}>2D 工程圖</span>
              )}
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              {currentDrawingUrl && (
                <button
                  onClick={() => { setViewTab('main'); setShowFeatureLayer(false); }}
                  style={{
                    fontSize: 12,
                    padding: '3px 10px',
                    background: viewTab === 'main' ? '#3B82F6' : '#262626',
                    border: 'none',
                    borderRadius: 4,
                    color: '#fff',
                    cursor: 'pointer',
                    fontWeight: viewTab === 'main' ? 700 : 500,
                  }}
                >
                  合圖
                </button>
              )}
              {featureLayerUrl && (
                <button
                  onClick={() => { setViewTab('features3d'); setShowFeatureLayer(true); }}
                  style={{
                    fontSize: 12,
                    padding: '3px 10px',
                    background: viewTab === 'features3d' ? '#06b6d4' : '#262626',
                    border: 'none',
                    borderRadius: 4,
                    color: '#fff',
                    cursor: 'pointer',
                    display: 'flex',
                    alignItems: 'center',
                    gap: 4,
                    fontWeight: viewTab === 'features3d' ? 700 : 500,
                  }}
                >
                  <Layers size={13} />
                  <span>特徵圖層 (3D)</span>
                </button>
              )}
              {/* 智慧特徵標註分頁按鈕 */}
              <button
                onClick={() => { setViewTab('smart_annotation'); setShowFeatureLayer(false); }}
                style={{
                  fontSize: 12,
                  padding: '3px 10px',
                  background: viewTab === 'smart_annotation' ? '#3b82f6' : '#262626',
                  border: 'none',
                  borderRadius: 4,
                  color: '#fff',
                  cursor: 'pointer',
                  display: 'flex',
                  alignItems: 'center',
                  gap: 4,
                  fontWeight: viewTab === 'smart_annotation' ? 700 : 500,
                }}
              >
                <Wand2 size={13} />
                <span>智慧特徵標註</span>
              </button>

              {viewTab === 'smart_annotation' && drawingHistory.length > 0 && <select
                aria-label="已生成圖面紀錄"
                value={customDrawingResult?.operation_id || ''}
                onChange={event => {
                  const entry = drawingHistory.find(item => item.operation_id === event.target.value);
                  if (entry) {
                    if (entry.result.annotation_settings?.length) restoreDrawingDraft(entry.result.annotation_settings, results?.model_id || results?.output_dir, selectedPart!, candidateEngine);
                    setCustomDrawingResult(entry.result); setShowFeatureLayer(false);
                  }
                }}
                style={{ maxWidth: 210, background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', padding: '5px 8px', fontSize: 11 }}
              >
                <option value="">已生成圖面（{drawingHistory.length}）</option>
                {drawingHistory.map(entry => <option key={entry.operation_id} value={entry.operation_id}>
                  {new Date(entry.completed_at).toLocaleString('zh-TW', { hour12: false })}
                </option>)}
              </select>}

              <span style={{ width: 1, height: 16, background: '#333', margin: '0 4px' }} />

              {frontViewUrl && (
                <a href={`${API_BASE}${frontViewUrl}?t=${Date.now()}`} target="_blank" rel="noreferrer" style={{ fontSize: 12, padding: '2px 8px', background: '#333', borderRadius: 4, color: '#ccc', textDecoration: 'none' }}>前視圖</a>
              )}
              {backViewUrl && (
                <a href={`${API_BASE}${backViewUrl}?t=${Date.now()}`} target="_blank" rel="noreferrer" style={{ fontSize: 12, padding: '2px 8px', background: '#333', borderRadius: 4, color: '#ccc', textDecoration: 'none' }}>背面視圖</a>
              )}
              {topViewUrl && (
                <a href={`${API_BASE}${topViewUrl}?t=${Date.now()}`} target="_blank" rel="noreferrer" style={{ fontSize: 12, padding: '2px 8px', background: '#333', borderRadius: 4, color: '#ccc', textDecoration: 'none' }}>俯視圖</a>
              )}
              {rightViewUrl && (
                <a href={`${API_BASE}${rightViewUrl}?t=${Date.now()}`} target="_blank" rel="noreferrer" style={{ fontSize: 12, padding: '2px 8px', background: '#333', borderRadius: 4, color: '#ccc', textDecoration: 'none' }}>右側視圖</a>
              )}
              {leftViewUrl && (
                <a href={`${API_BASE}${leftViewUrl}?t=${Date.now()}`} target="_blank" rel="noreferrer" style={{ fontSize: 12, padding: '2px 8px', background: '#333', borderRadius: 4, color: '#ccc', textDecoration: 'none' }}>左側視圖</a>
              )}
            </div>
          </div>

          {/* Center Main Display Area */}
          <div style={{ flex: 1, display: 'flex', background: '#0f172a', position: 'relative', overflow: 'hidden' }}>
            {viewTab === 'smart_annotation' ? (
              customDrawingResult?.png_url ? (
                <div style={{ flex: 1, position: 'relative', display: 'flex', flexDirection: 'column', height: '100%', background: '#090d16' }}>
                  {/* Custom Drawing Action Toolbar */}
                  <div style={{ padding: '8px 16px', background: '#171717', borderBottom: '1px solid #262626', display: 'flex', justifyContent: 'space-between', alignItems: 'center', zIndex: 10 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', minWidth: 0 }}>
                      <span style={{ fontSize: 12, fontWeight: 700, color: '#f5f5f5' }}>
                        客製工程圖 ({selectedPart})
                      </span>
                      {customDrawingResult.candidate_engine === 'experimental_v026' && <button type="button" onClick={() => { setLibraryArtifactId(customDrawingResult.artifact_id); setCaseLibraryOpen(true); }} style={{ background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', padding: '5px 9px', fontSize: 11 }}>加入我的推薦案例庫</button>}
                      <span style={{ fontSize: 11, background: '#166534', color: '#86efac', padding: '2px 8px', borderRadius: 4, fontWeight: 600 }}>
                        已完成標註
                      </span>
                      <span style={{ fontSize: 10, background: '#262626', color: '#bfdbfe', padding: '2px 7px', borderRadius: 4, border: '1px solid #1e3a8a' }}>
                        {customDrawingResult.candidate_engine === 'experimental_v026' ? '新版繪圖引擎' : '現行繪圖引擎'}
                      </span>
                      {customDrawingResult.candidate_engine === 'experimental_v026' && customDrawingResult.multiview_layout && (
                        <span
                          title={`View fill ${Math.round((customDrawingResult.multiview_layout.view_fill_ratio || 0) * 100)}%`}
                          style={{ fontSize: 10, background: '#172554', color: '#bfdbfe', padding: '2px 7px', borderRadius: 4, border: '1px solid #2563eb' }}
                        >
                          MULTIVIEW · {customDrawingResult.multiview_layout.paper || 'A3'} · {customDrawingResult.multiview_layout.scale_text || 'AUTO FIT'}
                        </span>
                      )}
                      {customDrawingResult.multiview_files && Object.entries(customDrawingResult.multiview_files).map(([viewName, files]: [string, any]) => (
                        <a
                          key={viewName}
                          href={`${API_BASE}${files.png_url}?t=${customDrawingResult.timestamp || Date.now()}`}
                          target="_blank"
                          rel="noreferrer"
                          style={{ fontSize: 10, color: '#93c5fd', textDecoration: 'none', border: '1px solid #334155', borderRadius: 3, padding: '2px 5px' }}
                        >
                          {viewName.toUpperCase()}
                        </a>
                      ))}
                    </div>
                    <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                      {/* Return / Delete Image Button */}
                      <button
                        onClick={() => {
                          setCustomDrawingResult(null);
                          setDrawingPan({ x: 0, y: 0 });
                          setAnnotationZoom(1);
                        }}
                        title="清除當前圖紙並返回 3D 模型重新調整特徵標註"
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          gap: 5,
                          fontSize: 11,
                          padding: '4px 10px',
                          background: '#334155',
                          color: '#f8fafc',
                          border: '1px solid #475569',
                          borderRadius: 4,
                          cursor: 'pointer',
                          fontWeight: 600,
                          transition: 'all 0.15s ease'
                        }}
                        onMouseEnter={(e) => (e.currentTarget.style.background = '#475569')}
                        onMouseLeave={(e) => (e.currentTarget.style.background = '#334155')}
                      >
                        <RotateCcw size={13} />
                        <span>返回 3D 檢視</span>
                      </button>

                      {/* Zoom Controls & Pan Reset */}
                      <div style={{ display: 'flex', gap: 4, background: '#1f1f1f', padding: '2px 6px', borderRadius: 4, border: '1px solid #333' }}>
                        <button onClick={() => setAnnotationZoom(z => Math.max(0.4, Number((z - 0.2).toFixed(2))))} title="縮小" style={{ background: 'transparent', border: 'none', color: '#cbd5e1', cursor: 'pointer', padding: 4 }}><ZoomOut size={14} /></button>
                        <span style={{ fontSize: 11, color: '#94a3b8', minWidth: 36, textAlign: 'center', lineHeight: '22px' }}>{Math.round(annotationZoom * 100)}%</span>
                        <button onClick={() => setAnnotationZoom(z => Math.min(4.0, Number((z + 0.2).toFixed(2))))} title="放大" style={{ background: 'transparent', border: 'none', color: '#cbd5e1', cursor: 'pointer', padding: 4 }}><ZoomIn size={14} /></button>
                        <button
                          onClick={() => { setAnnotationZoom(1); setDrawingPan({ x: 0, y: 0 }); }}
                          title="重設大小與置中"
                          style={{ background: 'transparent', border: 'none', color: '#38bdf8', cursor: 'pointer', fontSize: 10, fontWeight: 700, padding: '0 4px' }}
                        >
                          1x 重設
                        </button>
                      </div>

                      {/* Download Actions */}
                      {customDrawingResult.dxf_url && (
                        <a
                          href={`${API_BASE}${customDrawingResult.dxf_url}`}
                          download
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4,
                            fontSize: 11,
                            padding: '4px 10px',
                            background: '#0284c7',
                            color: '#fff',
                            borderRadius: 4,
                            textDecoration: 'none',
                            fontWeight: 600,
                          }}
                        >
                          <Download size={13} />
                          <span>下載 DXF</span>
                        </a>
                      )}
                      {customDrawingResult.pdf_url && (
                        <a
                          href={`${API_BASE}${customDrawingResult.pdf_url}?t=${customDrawingResult.timestamp || Date.now()}`}
                          target="_blank"
                          rel="noreferrer"
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4,
                            fontSize: 11,
                            padding: '4px 10px',
                            background: '#2563eb',
                            color: '#fff',
                            borderRadius: 4,
                            textDecoration: 'none',
                            fontWeight: 600,
                          }}
                        >
                          <FileText size={13} />
                          <span>檢視 PDF</span>
                        </a>
                      )}
                      {customDrawingResult.svg_url && (
                        <a
                          href={`${API_BASE}${customDrawingResult.svg_url}?t=${customDrawingResult.timestamp || Date.now()}`}
                          target="_blank"
                          rel="noreferrer"
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4,
                            fontSize: 11,
                            padding: '4px 10px',
                            background: '#0d9488',
                            color: '#fff',
                            borderRadius: 4,
                            textDecoration: 'none',
                            fontWeight: 600,
                          }}
                        >
                          <Layers size={13} />
                          <span>檢視 SVG</span>
                        </a>
                      )}
                    </div>
                  </div>

                  {/* High-Res Drawing Image Viewport with Interactive Pan/Drag & Wheel Zoom */}
                  <div
                    style={{
                      flex: 1,
                      overflow: 'hidden',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      position: 'relative',
                      cursor: isPanningDrawing ? 'grabbing' : 'grab',
                      background: '#060911',
                      userSelect: 'none',
                    }}
                    onMouseDown={(e) => {
                      if (e.button === 0) {
                        setIsPanningDrawing(true);
                        setPanStart({ x: e.clientX - drawingPan.x, y: e.clientY - drawingPan.y });
                      }
                    }}
                    onMouseMove={(e) => {
                      if (isPanningDrawing) {
                        setDrawingPan({ x: e.clientX - panStart.x, y: e.clientY - panStart.y });
                      }
                    }}
                    onMouseUp={() => setIsPanningDrawing(false)}
                    onMouseLeave={() => setIsPanningDrawing(false)}
                    onWheel={(e) => {
                      e.preventDefault();
                      const zoomDelta = e.deltaY < 0 ? 0.15 : -0.15;
                      setAnnotationZoom(z => Math.max(0.3, Math.min(4.5, Number((z + zoomDelta).toFixed(2)))));
                    }}
                  >
                    <img
                      src={`${API_BASE}${customDrawingResult.png_url}?t=${customDrawingResult.timestamp || Date.now()}`}
                      alt="Custom Drawing"
                      draggable={false}
                      style={{
                        transform: `translate(${drawingPan.x}px, ${drawingPan.y}px) scale(${annotationZoom})`,
                        transformOrigin: 'center center',
                        maxWidth: '90%',
                        maxHeight: '90%',
                        transition: isPanningDrawing ? 'none' : 'transform 0.08s ease-out',
                        boxShadow: '0 16px 48px rgba(0,0,0,0.8)',
                        borderRadius: 4,
                        border: '1px solid #262626',
                        background: '#000',
                        pointerEvents: 'none',
                      }}
                    />

                    {/* Navigation Pan Hint */}
                    <div style={{ position: 'absolute', bottom: 12, left: 12, background: 'rgba(23, 23, 23, 0.9)', backdropFilter: 'blur(6px)', border: '1px solid #333', borderRadius: 4, padding: '4px 10px', color: '#a3a3a3', fontSize: 11, display: 'flex', alignItems: 'center', gap: 6, pointerEvents: 'none' }}>
                      <Layers size={13} color="#3b82f6" />
                      <span>滑鼠左鍵按住拖曳平移 | 滾輪縮放 | 工具列 1x 重設</span>
                    </div>
                  </div>
                </div>
              ) : (
                <div style={{ flex: 1, position: 'relative', display: 'flex', flexDirection: 'column', height: '100%', background: '#0a0a0a' }}>
                  {/* Studio Hero State with 3D Preview */}
                  <div style={{ padding: '8px 16px', background: '#171717', borderBottom: '1px solid #262626', display: 'flex', alignItems: 'center', justifyContent: 'space-between', zIndex: 10 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <Layers size={15} color="#94a3b8" />
                      <span style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                        智慧特徵標註 — 請於右側選取欲標註特徵與視角設定
                      </span>
                    </div>
                    <span style={{ fontSize: 11, color: '#a3a3a3' }}>
                      零件: <strong style={{ color: '#38bdf8' }}>{selectedPart || '未選取'}</strong>
                    </span>
                  </div>

                  <div style={{ flex: 1, position: 'relative' }}>
                    {(isLoadingFeatures || isLoadingCandidateRules) && (
                      <div style={{ position: 'absolute', inset: 0, background: 'rgba(10, 10, 10, 0.85)', backdropFilter: 'blur(6px)', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', zIndex: 25, gap: 12 }}>
                        <Loader2 size={32} color="#3b82f6" className="animate-spin" />
                        <span style={{ fontSize: 13, color: '#f5f5f5', fontWeight: 600 }}>
                          正在分析 3D 模型特徵與標註幾何規則...
                        </span>
                        <span style={{ fontSize: 11, color: '#737373' }}>
                          正在動態計算拓撲面與尺寸規格，請稍候
                        </span>
                      </div>
                    )}

                    {currentStlUrl ? (
                      <Canvas
                        key={`studio-3d-${currentStlUrl}`}
                        camera={{ position: [40, 40, 40], fov: 45, near: 0.01, far: 100000 }}
                        gl={{ antialias: true, powerPreference: 'high-performance' }}
                        onCreated={({ gl }) => {
                          gl.setPixelRatio(Math.min(window.devicePixelRatio, 2));
                        }}
                      >
                        <color attach="background" args={["#0a0a0a"]} />
                        <ambientLight intensity={0.9} />
                        <directionalLight position={[100, 100, 100]} intensity={1.8} />
                        <directionalLight position={[-100, -50, -100]} intensity={0.7} />
                        <pointLight position={[0, 100, 0]} intensity={0.6} />

                        <SinglePartViewerWithFeatures
                          stlUrl={currentStlUrl}
                          featureRecords={smartFeatureRecords}
                          selectedFeatureIds={smartSelectedFeatureIds}
                          hoveredFeatureId={hoveredFeatureId}
                          focusedFeatureId={focusedFeatureId}
                          viewMode={feature3DViewMode}
                          onHoverFeature={setHoveredFeatureId}
                          onSelectFeature={focusAnnotationRuleFrom3D}
                          onModelLoaded={setFeature3DModelRadius}
                        />

                        <OrbitControls makeDefault enableDamping dampingFactor={0.1} />
                        <gridHelper args={[Math.max(20, Math.ceil(feature3DModelRadius * 2.5)), 20, '#262626', '#171717']} />
                      </Canvas>
                    ) : (
                      <div style={{ flex: 1, height: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', color: '#64748b', flexDirection: 'column' }}>
                        <AlertTriangle size={36} style={{ marginBottom: 12, opacity: 0.4 }} />
                        <span style={{ fontSize: 13 }}>請從左側目錄選擇零件</span>
                      </div>
                    )}

                    {/* Quick View Controls */}
                    <div style={{ position: 'absolute', top: 12, right: 12, display: 'flex', gap: 6, zIndex: 10 }}>
                      {[
                        { key: 'iso', label: '等角 ISO' },
                        { key: 'top', label: '俯視 Top' },
                        { key: 'front', label: '正視 Front' },
                        { key: 'right', label: '側視 Right' },
                        { key: 'fit', label: '置中 Fit' },
                      ].map(v => (
                        <button
                          key={v.key}
                          onClick={() => setFeature3DViewMode({ type: v.key, ts: Date.now() })}
                          style={{
                            background: '#171717',
                            border: '1px solid #333',
                            borderRadius: 4,
                            padding: '4px 9px',
                            color: '#cbd5e1',
                            fontSize: 11,
                            cursor: 'pointer',
                            fontWeight: 500,
                          }}
                        >
                          {v.label}
                        </button>
                      ))}
                    </div>

                    {/* Floating Callout Button */}
                    <div style={{ position: 'absolute', bottom: 20, left: '50%', transform: 'translateX(-50%)', background: '#171717', border: '1px solid #262626', borderRadius: 6, padding: '8px 16px', display: 'flex', alignItems: 'center', gap: 12, boxShadow: '0 4px 16px rgba(0,0,0,0.6)', zIndex: 10 }}>
                      <Layers size={15} color="#3b82f6" />
                      <span style={{ fontSize: 12, color: '#e5e5e5' }}>
                        已選取 <strong style={{ color: '#38bdf8' }}>{selectedRuleIds.size}</strong> 條標註規則
                      </span>
                      <button
                        onClick={handleRenderCustomDrawing}
                        disabled={isRenderingDrawing || selectedRuleIds.size === 0}
                        style={{
                          background: selectedRuleIds.size > 0 ? '#2563eb' : '#262626',
                          color: '#fff',
                          border: 'none',
                          borderRadius: 4,
                          padding: '5px 12px',
                          fontSize: 12,
                          fontWeight: 600,
                          cursor: selectedRuleIds.size > 0 ? 'pointer' : 'not-allowed',
                          display: 'flex',
                          alignItems: 'center',
                          gap: 6,
                        }}
                      >
                        {isRenderingDrawing ? <Loader2 size={13} className="animate-spin" /> : <Layers size={13} />}
                        <span>{isRenderingDrawing ? '生成中...' : '產出標註工程圖'}</span>
                      </button>
                    </div>
                  </div>
                </div>
              )
            ) : viewTab === 'features3d' ? (
              currentStlUrl ? (
                <div style={{ flex: 1, position: 'relative', cursor: 'grab' }}>
                  {isLoadingFeatures && (
                    <div style={{ position: 'absolute', inset: 0, background: 'rgba(9, 13, 22, 0.85)', backdropFilter: 'blur(6px)', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', zIndex: 25, gap: 12 }}>
                      <Loader2 size={38} color="#38bdf8" className="animate-spin" />
                      <span style={{ fontSize: 14, color: '#f8fafc', fontWeight: 700, letterSpacing: 0.5 }}>
                        正在即時提取 3D 特徵圖層...
                      </span>
                      <span style={{ fontSize: 12, color: '#94a3b8' }}>
                        正在分析零件拓撲面與特徵幾何，請稍候
                      </span>
                    </div>
                  )}

                  <Canvas
                    key={`feature-3d-${currentStlUrl}`}
                    camera={{ position: [40, 40, 40], fov: 45, near: 0.01, far: 100000 }}
                    gl={{ antialias: true, powerPreference: 'high-performance' }}
                    onCreated={({ gl }) => {
                      gl.setPixelRatio(Math.min(window.devicePixelRatio, 2));
                    }}
                  >
                    <color attach="background" args={["#090d16"]} />
                    <ambientLight intensity={0.9} />
                    <directionalLight position={[100, 100, 100]} intensity={1.8} />
                    <directionalLight position={[-100, -50, -100]} intensity={0.7} />
                    <pointLight position={[0, 100, 0]} intensity={0.6} />

                    <SinglePartViewerWithFeatures
                      stlUrl={currentStlUrl}
                      featureRecords={featureRecords}
                      selectedFeatureIds={selectedFeatureIds}
                      hoveredFeatureId={hoveredFeatureId}
                      focusedFeatureId={focusedFeatureId}
                      viewMode={feature3DViewMode}
                      onHoverFeature={setHoveredFeatureId}
                      onSelectFeature={(id) => {
                        setFocusedFeatureId(id);
                        toggleFeature(id);
                      }}
                      onModelLoaded={setFeature3DModelRadius}
                    />

                    <OrbitControls makeDefault enableDamping dampingFactor={0.1} />
                    <gridHelper args={[Math.max(20, Math.ceil(feature3DModelRadius * 2.5)), 20, '#1e293b', '#0f172a']} />
                  </Canvas>

                  {/* 3D Quick View Toolbar */}
                  <div style={{ position: 'absolute', top: 12, right: 12, display: 'flex', gap: 6, zIndex: 10 }}>
                    {[
                      { key: 'iso', label: '等角 ISO' },
                      { key: 'top', label: '俯視 Top' },
                      { key: 'front', label: '正視 Front' },
                      { key: 'right', label: '側視 Right' },
                      { key: 'fit', label: '自適應置中 Fit' },
                    ].map(v => (
                      <button
                        key={v.key}
                        onClick={() => setFeature3DViewMode({ type: v.key, ts: Date.now() })}
                        style={{
                          background: 'rgba(15, 23, 42, 0.85)',
                          backdropFilter: 'blur(6px)',
                          border: '1px solid #334155',
                          borderRadius: 6,
                          padding: '4px 9px',
                          color: '#cbd5e1',
                          fontSize: 11,
                          cursor: 'pointer',
                          fontWeight: 600,
                          transition: 'all 0.15s ease',
                        }}
                        onMouseEnter={(e) => { e.currentTarget.style.background = '#0284c7'; e.currentTarget.style.color = '#fff'; }}
                        onMouseLeave={(e) => { e.currentTarget.style.background = 'rgba(15, 23, 42, 0.85)'; e.currentTarget.style.color = '#cbd5e1'; }}
                      >
                        {v.label}
                      </button>
                    ))}
                  </div>

                  {/* 3D Navigation Hint */}
                  <div style={{ position: 'absolute', bottom: 12, left: 12, background: 'rgba(15, 23, 42, 0.85)', backdropFilter: 'blur(6px)', border: '1px solid #334155', borderRadius: 6, padding: '4px 10px', color: '#94a3b8', fontSize: 11, display: 'flex', alignItems: 'center', gap: 6, pointerEvents: 'none' }}>
                    <Sparkles size={13} color="#38bdf8" />
                    <span>左鍵旋轉 | 右鍵平移 | 滾輪縮放 | 點選標籤互動</span>
                  </div>
                </div>
              ) : (
                <div style={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', color: '#64748b', flexDirection: 'column' }}>
                  <AlertTriangle size={36} style={{ marginBottom: 12, opacity: 0.4 }} />
                  <span style={{ fontSize: 13 }}>請從左側選擇零件以檢視 3D 特徵</span>
                </div>
              )
            ) : (
              activeDrawingUrl ? (
                <iframe
                  src={`${API_BASE}${activeDrawingUrl}?t=${Date.now()}#view=FitH`}
                  title="2D Drawing"
                  style={{ width: '100%', height: '100%', border: 'none' }}
                />
              ) : (
                <div style={{ flex: 1, display: 'flex', color: '#555', flexDirection: 'column', alignItems: 'center', justifyContent: 'center' }}>
                  <File size={48} style={{ marginBottom: 16, opacity: 0.2 }} />
                  <span>從左側選擇零件查看工程圖</span>
                </div>
              )
            )}
          </div>
        </div>

        {/* Right Panel: Smart Annotation Studio Controller OR Feature Inspector OR 3D Viewer */}
        <div style={{ width: viewTab === 'smart_annotation' ? '42%' : (viewTab === 'features3d' || showFeatureLayer) ? '38%' : '33%', minWidth: 340, display: 'flex', flexDirection: 'column', background: '#111', transition: 'width 0.2s ease' }}>
          {viewTab === 'smart_annotation' ? (() => {
            const filtered = candidateRules.filter(r => {
              const rId = r.id || r.rule_id;
              const cat = (r.category || r.type || '').toLowerCase();
              const dimType = (r.dim_type || '').toLowerCase();
              let matchType = true;
              if (ruleFilter === 'shaft') matchType = cat.includes('shaft') || cat.includes('boss') || cat.includes('journal') || dimType.includes('diameter');
              else if (ruleFilter === 'groove') matchType = cat.includes('groove') || cat.includes('slot') || cat.includes('torus');
              else if (ruleFilter === 'cone' || ruleFilter === 'chamfer') matchType = cat.includes('chamfer') || cat.includes('cone') || cat.includes('taper');
              else if (ruleFilter === 'step') matchType = cat.includes('step');
              else if (ruleFilter === 'fillet') matchType = cat.includes('fillet') || cat.includes('round');
              else if (ruleFilter === 'hole') matchType = cat.includes('hole');
              else if (ruleFilter === 'datum') matchType = cat.includes('datum') || cat.includes('axis') || dimType.includes('centerline');
              else if (ruleFilter === 'overall') matchType = cat.includes('overall') || cat.includes('bbox');
              else if (ruleFilter === 'pattern') matchType = cat.includes('pattern') || cat.includes('pcd');
              else if (ruleFilter === 'thickness') matchType = cat.includes('thickness') || cat.includes('wall');

              if (!matchType) return false;
              if (!ruleSearch) return true;
              const q = ruleSearch.toLowerCase();
              return (
                (rId && rId.toLowerCase().includes(q)) ||
                (r.name && r.name.toLowerCase().includes(q)) ||
                (cat && cat.includes(q)) ||
                (dimType && dimType.includes(q))
              );
            });

            const allFilteredSelected = filtered.length > 0 && filtered.every(r => selectedRuleIds.has(r.id || r.rule_id));

            return (
              <div style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#0f0f0f' }}>
                {/* Panel Header */}
                <div style={{ height: 44, borderBottom: '1px solid #262626', background: '#171717', display: 'flex', alignItems: 'center', padding: '0 14px', justifyContent: 'space-between' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                    <Layers size={15} color="#3b82f6" />
                    <span>標註控制台</span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    {user.role === 'ADMIN' ? (
                      <div style={{ display: 'flex', border: '1px solid #404040', borderRadius: 4, overflow: 'hidden' }}>
                        {([
                          ['v3_aag', 'V5.5 AAG'],
                          ['experimental_v026', 'V2 [Archive]'],
                          ['legacy_smart', 'V1 [Archive]'],
                        ] as const).map(([engineId, label], idx) => (
                          <button
                            key={engineId}
                            type="button"
                            onClick={() => {
                              setCandidateEngine(engineId);
                              setSelectedRuleIds(new Set());
                              setCustomDrawingResult(null);
                              if (engineId !== 'experimental_v026') setIncludeHalfSection(false);
                            }}
                            style={{
                              background: candidateEngine === engineId ? '#2563eb' : '#262626',
                              color: candidateEngine === engineId ? '#ffffff' : '#d4d4d4',
                              border: 'none',
                              borderRight: idx < 2 ? '1px solid #404040' : 'none',
                              padding: '4px 7px',
                              fontSize: 10,
                              fontWeight: 600,
                              cursor: 'pointer',
                            }}
                          >
                            {label}
                          </button>
                        ))}
                      </div>
                    ) : null}
                    <button
                      type="button"
                      onClick={reanalyzeWholeModel}
                      disabled={isSubmittingModelReanalysis}
                      title="使用保留的原始 STEP，重新進入完整 CAD 模型分析佇列"
                      style={{ display: 'flex', alignItems: 'center', gap: 4, padding: '4px 7px', borderRadius: 4, border: '1px solid #2563eb', background: '#262626', color: '#bfdbfe', fontSize: 10, fontWeight: 600, cursor: isSubmittingModelReanalysis ? 'not-allowed' : 'pointer', opacity: isSubmittingModelReanalysis ? 0.55 : 1 }}
                    >
                      <RotateCcw size={11} className={isSubmittingModelReanalysis ? 'animate-spin' : ''} />
                      <span>{isSubmittingModelReanalysis ? '送入佇列中' : '重新解析整個模型'}</span>
                    </button>
                    {user.role === 'ADMIN' && (
                      <button
                        type="button"
                        onClick={reanalyzeSelectedPart}
                        disabled={!selectedPart || isLoadingFeatures || isLoadingCandidateRules}
                        title="忽略舊快取，強制刷新此零件的 3D 特徵與標註候選"
                        style={{ display: 'flex', alignItems: 'center', gap: 4, padding: '4px 7px', borderRadius: 4, border: '1px solid #404040', background: '#262626', color: '#d4d4d4', fontSize: 10, fontWeight: 600, cursor: (!selectedPart || isLoadingFeatures || isLoadingCandidateRules) ? 'not-allowed' : 'pointer', opacity: (!selectedPart || isLoadingFeatures || isLoadingCandidateRules) ? 0.55 : 1 }}
                      >
                        <RotateCcw size={11} className={isReanalyzingPart ? 'animate-spin' : ''} />
                        <span>{isReanalyzingPart ? '刷新中' : '刷新此零件'}</span>
                      </button>
                    )}
                    <span style={{ fontSize: 11, background: '#262626', color: '#a3a3a3', border: '1px solid #333', padding: '2px 8px', borderRadius: 4, fontWeight: 600 }}>
                      {selectedRuleIds.size} / {candidateRules.length} 規則已選
                    </span>
                  </div>
                </div>

                {analysisLoadError && (
                  <div style={{ padding: '7px 12px', background: '#2a1717', borderBottom: '1px solid #7f1d1d', color: '#fca5a5', fontSize: 10, lineHeight: 1.45, display: 'flex', alignItems: 'center', gap: 7 }}>
                    <AlertTriangle size={13} />
                    <span>{String(analysisLoadError)}</span>
                  </div>
                )}

                {(candidateEngine === 'legacy_smart' || candidateEngine === 'experimental_v026') && (
                  <div style={{ padding: '7px 12px', background: '#261e12', borderBottom: '1px solid #92400e', color: '#fcd34d', fontSize: 10, lineHeight: 1.45, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
                    <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      <AlertTriangle size={12} />
                      <span>
                        已封存引擎 [Archive]：{candidateEngine === 'experimental_v026' ? 'V2 實驗引擎' : 'V1 舊版引擎'}（僅供管理員對照與回歸查核；一般工程師預設使用 V3 AAG）。
                      </span>
                    </span>
                    <button
                      type="button"
                      onClick={() => { setCandidateEngine('v3_aag'); setCustomDrawingResult(null); }}
                      style={{ background: '#2563eb', border: 'none', borderRadius: 3, color: '#ffffff', padding: '3px 8px', fontSize: 10, fontWeight: 600, cursor: 'pointer', flexShrink: 0 }}
                    >
                      切回 V3 AAG
                    </button>
                  </div>
                )}

                {candidateEngine === 'experimental_v026' && (
                  <div style={{ padding: '7px 12px', background: '#172033', borderBottom: '1px solid #1e3a8a', color: '#bfdbfe', fontSize: 10, lineHeight: 1.45, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
                    <span>
                      新版引擎已接入特徵選取與獨立多視圖產圖。
                      {candidateEngineMeta?.analysisMethod ? ` 分析版本：${candidateEngineMeta.analysisMethod}` : ''}
                      {candidateEngineMeta?.cached ? '（快取）' : ''}
                    </span>
                    <label style={{ display: 'flex', alignItems: 'center', gap: 5, whiteSpace: 'nowrap', cursor: 'pointer', color: '#dbeafe' }}>
                      <input
                        type="checkbox"
                        checked={includeHalfSection}
                        onChange={(event) => setIncludeHalfSection(event.target.checked)}
                        style={{ accentColor: '#2563eb' }}
                      />
                      加入半剖視圖
                    </label>
                  </div>
                )}

                {/* CAD-RAG AI 智慧公差決策區塊 (CAD-RAG AI Tolerance Studio) */}
                {!isLoadingCandidateRules && candidateRules.length === 0 && featureRecords.length > 0 && (
                  <div style={{ padding: '7px 12px', background: '#1c2430', borderBottom: '1px solid #334155', color: '#cbd5e1', fontSize: 10, lineHeight: 1.45 }}>
                    此繪圖引擎沒有產生可繪製的標註候選；3D 視窗目前顯示共用 canonical 特徵。可由管理員按「刷新此零件」確認最新結果。
                  </div>
                )}
                <div style={{ padding: '10px 12px', background: '#121212', borderBottom: '1px solid #262626', display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      <Cpu size={14} color="#3b82f6" />
                      <span style={{ fontSize: 11, fontWeight: 700, color: '#f5f5f5', letterSpacing: 0.5 }}>
                        CAD-RAG 智慧公差推薦
                      </span>
                      <span style={{ fontSize: 9, lineHeight: 1, padding: '3px 5px', borderRadius: 3, border: '1px solid #b45309', background: '#292117', color: '#fbbf24', fontWeight: 700, letterSpacing: 0.6 }}>
                        BETA
                      </span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 5 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 4, background: '#1a2234', border: '1px solid #1e3a8a', padding: '2px 6px', borderRadius: 3 }}>
                        <Database size={11} color="#60a5fa" />
                        <span style={{ fontSize: 10, color: '#93c5fd', fontWeight: 600 }}>
                          案例庫: {toleranceStats?.total_cases ?? 70} 筆
                        </span>
                      </div>
                      <button
                        type="button"
                        onClick={() => toggleControllerSection('cad-rag')}
                        title={collapsedControllerSections.has('cad-rag') ? '展開智慧公差推薦' : '收合智慧公差推薦'}
                        style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', width: 24, height: 24, border: '1px solid #404040', borderRadius: 3, background: '#262626', color: '#d4d4d4', cursor: 'pointer', padding: 0 }}
                      >
                        {collapsedControllerSections.has('cad-rag') ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                      </button>
                    </div>
                  </div>

                  {!collapsedControllerSections.has('cad-rag') && (
                    <>
                  {user.role === 'ADMIN' && candidateEngine === 'experimental_v026' && <div style={{ padding: 8, border: '1px solid #404040', borderRadius: 4, background: '#171717', fontSize: 11 }}>
                    <label style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span>公差推薦引擎</span>
                      <select aria-label="公差推薦引擎" value={experimentalTolerance ? 'native_v1' : 'current'} disabled={isRecommendingTolerances}
                        onChange={event => { setExperimentalTolerance(event.target.value === 'native_v1'); setAiRecommendations({}); setRecommendSummary(null); }}
                        style={{ background: '#262626', color: '#d4d4d4', border: '1px solid #404040', padding: 5, borderRadius: 3 }}>
                        <option value="current">現行推薦（比較基準）</option><option value="native_v1">原生尺寸推薦 V1（實驗）</option>
                      </select>
                    </label>
                    {experimentalTolerance && <p style={{ color: '#a3a3a3', lineHeight: 1.5, marginBottom: 0 }}>依下方來源搜尋公司歷史與明確加入的新版案例，不使用個人權重。互斥公差需確認；未驗證尺寸停止推薦。目前尚未證明未知零件的推薦精準度。</p>}
                  </div>}
                  <div style={{ display: 'flex', alignItems: 'flex-start', gap: 6, padding: '6px 8px', borderRadius: 4, border: '1px solid #78350f', background: '#211a12', color: '#fcd34d', fontSize: 10, lineHeight: 1.45 }}>
                    <AlertTriangle size={13} style={{ flex: '0 0 auto', marginTop: 1 }} />
                    <span>Beta 決策輔助：推薦結果與歷史案例必須經工程師覆核，不可直接作為正式製造公差。</span>
                  </div>

                  {user.role === 'ADMIN' && candidateEngine === 'experimental_v026' && experimentalTolerance ? <RecommendationScopePanel
                    source={caseSource} tags={recommendationTags} customers={caseCustomers} collections={caseCollections}
                    tagIds={new Set([...recommendationTagIds].filter(id => recommendationTags.some(tag => tag.id === id && tag.dimension !== 'COMPANY_DATABASE')))}
                    customerId={sourceCustomerId} collectionIds={sourceCollectionIds} match={recommendationTagMatch}
                    onSource={source => { setCaseSource(source); if (source === 'COMPANY') { setSourceCustomerId(''); setSourceCollectionIds([]); } }}
                    onTags={setRecommendationTagIds} onCustomer={setSourceCustomerId} onCollections={setSourceCollectionIds} onMatch={setRecommendationTagMatch}
                    onManage={() => { setLibraryArtifactId(undefined); setCaseLibraryOpen(true); }}
                  /> : <div style={{ border: '1px solid #333', background: '#171717', padding: 8, borderRadius: 4 }}>
                    <div style={{ fontSize: 10, color: '#d4d4d4', fontWeight: 700, marginBottom: 7 }}>現行比較推薦範圍</div>
                    <select aria-label="現行分類符合方式" value={recommendationTagMatch} onChange={event => setRecommendationTagMatch(event.target.value as 'ANY' | 'ALL')} style={{ background: '#262626', color: '#ddd', border: '1px solid #444', fontSize: 10 }}><option value="ANY">符合任一標籤</option><option value="ALL">符合全部標籤</option></select>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5, marginTop: 7 }}>{recommendationTags.map(tag => <label key={tag.id} style={{ fontSize: 10 }}><input type="checkbox" checked={recommendationTagIds.has(tag.id)} onChange={event => setRecommendationTagIds(previous => { const next = new Set(previous); event.target.checked ? next.add(tag.id) : next.delete(tag.id); return next; })} />{tag.name}</label>)}</div>
                  </div>}

                  {recommendationScopeError && <div role="alert" style={{ border: '1px solid #78350f', background: '#262626', padding: 10, borderRadius: 4, color: '#fbbf24', fontSize: 11, lineHeight: 1.6 }}>{recommendationScopeError}</div>}
                  <div style={{ border: '1px solid #333', background: '#171717', padding: 8, borderRadius: 4 }}>
                    <div style={{ fontSize: 10, color: '#d4d4d4', fontWeight: 700, marginBottom: 7 }}>本次成品儲存標籤</div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5 }}>
                      {recommendationTags.filter(tag => candidateEngine !== 'experimental_v026' || tag.dimension !== 'COMPANY_DATABASE').map(tag => {
                        const active = storageTagIds.has(tag.id);
                        return <button key={`storage-${tag.id}`} type="button" onClick={() => setStorageTagIds(previous => { const next = new Set(previous); active ? next.delete(tag.id) : next.add(tag.id); return next; })} style={{ border: `1px solid ${active ? '#2563eb' : '#444'}`, background: active ? '#1e3a8a' : '#262626', color: active ? '#bfdbfe' : '#aaa', padding: '4px 6px', fontSize: 9, cursor: 'pointer' }}>{tag.name}</button>;
                      })}
                    </div>
                  </div>

                  <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                    <button
                      onClick={handleAiRecommendTolerances}
                      disabled={isRecommendingTolerances || candidateRules.length === 0}
                      style={{
                        flex: 1,
                        background: isRecommendingTolerances ? '#1e3a8a' : '#1d4ed8',
                        border: '1px solid #2563eb',
                        borderRadius: 4,
                        color: '#fff',
                        fontSize: 11,
                        padding: '6px 12px',
                        fontWeight: 600,
                        cursor: isRecommendingTolerances ? 'not-allowed' : 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        gap: 6,
                      }}
                    >
                      {isRecommendingTolerances ? (
                        <Loader2 size={13} className="animate-spin" />
                      ) : (
                        <Sparkles size={13} />
                      )}
                      <span>{isRecommendingTolerances ? '正在進行 CAD-RAG 檢索推論...' : '一鍵智慧推薦公差（CAD-RAG／規則）'}</span>
                    </button>
                  </div>

                  {recommendSummary && (
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, fontSize: 10, color: '#a3a3a3', background: '#18181b', padding: '4px 8px', borderRadius: 3, border: '1px solid #27272a' }}>
                      <span>已完成 {recommendSummary.total_rules} 條規則推薦 · 產品族 {recommendSummary.product_family || '未識別'} · 零件 {recommendSummary.part_type || 'GENERAL'}</span>
                      <span style={{ color: '#34d399', fontWeight: 600 }}>{recommendSummary.high_confidence_count} 項高信心度匹配</span>
                    </div>
                  )}
                  {recommendSummary && (
                    <div style={{ fontSize: 10, color: externalPredictionMeta ? '#93c5fd' : '#737373', background: '#18181b', padding: '4px 8px', borderRadius: 3, border: `1px solid ${externalPredictionMeta ? '#1e3a8a' : '#27272a'}` }}>
                      {externalPredictionMeta
                        ? `外部神經模型：${externalPredictionMeta.provider} / ${externalPredictionMeta.model_name} ${externalPredictionMeta.model_version} · ${Object.keys(externalPredictionsByRule).length} 筆，可在各規則中比較後採用`
                        : '尚未收到此外部模型／零件的神經網路公差預測；CAD-RAG 與規則結果仍可獨立使用'}
                    </div>
                  )}
                    </>
                  )}
                </div>

                {/* 樣板風格庫與一鍵套用區塊 (Template Preset Section) */}
                <div style={{ padding: '10px 12px', background: '#141414', borderBottom: '1px solid #262626' }}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 6 }}>
                    <span style={{ fontSize: 11, fontWeight: 600, color: '#a3a3a3', textTransform: 'uppercase', letterSpacing: 0.5 }}>
                      風格偏好樣板 (Template Presets)
                    </span>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 5 }}>
                      {!collapsedControllerSections.has('templates') && (
                        <button
                          onClick={() => setSaveTemplateModalOpen(true)}
                          style={{ background: 'transparent', border: '1px solid #404040', borderRadius: 3, color: '#cbd5e1', fontSize: 10, padding: '2px 6px', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 3, fontWeight: 500 }}
                        >
                          <Save size={11} />
                          <span>儲存為新樣板</span>
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => toggleControllerSection('templates')}
                        title={collapsedControllerSections.has('templates') ? '展開風格偏好樣板' : '收合風格偏好樣板'}
                        style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', width: 24, height: 24, border: '1px solid #404040', borderRadius: 3, background: '#262626', color: '#d4d4d4', cursor: 'pointer', padding: 0 }}
                      >
                        {collapsedControllerSections.has('templates') ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                      </button>
                    </div>
                  </div>

                  <div style={{ display: collapsedControllerSections.has('templates') ? 'none' : 'flex', gap: 6 }}>
                    <select
                      value={selectedTemplateId}
                      onChange={(e) => setSelectedTemplateId(e.target.value)}
                      style={{
                        flex: 1,
                        background: '#1f1f1f',
                        border: '1px solid #333',
                        borderRadius: 4,
                        color: '#f5f5f5',
                        padding: '5px 8px',
                        fontSize: 11,
                        outline: 'none',
                        cursor: 'pointer',
                      }}
                    >
                      {annotationTemplates.map(t => (
                        <option key={t.id} value={t.id}>
                          {t.name}
                        </option>
                      ))}
                    </select>

                    <button
                      onClick={() => handleApplyTemplate(selectedTemplateId)}
                      style={{
                        background: '#2563eb',
                        border: 'none',
                        borderRadius: 4,
                        color: '#fff',
                        fontSize: 11,
                        padding: '5px 12px',
                        fontWeight: 600,
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        whiteSpace: 'nowrap',
                      }}
                    >
                      <CheckCircle size={12} />
                      <span>套用樣板</span>
                    </button>

                    {!selectedTemplateId.endsWith('_standard_preset') && (
                      <button
                        onClick={() => handleDeleteTemplate(selectedTemplateId)}
                        title="刪除此自訂樣板"
                        style={{
                          background: '#7f1d1d',
                          border: '1px solid #991b1b',
                          borderRadius: 4,
                          color: '#fca5a5',
                          padding: '5px',
                          cursor: 'pointer',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'center',
                        }}
                      >
                        <Trash2 size={13} />
                      </button>
                    )}
                  </div>
                </div>

                {/* Batch Action Bar */}
                <div style={{ padding: '6px 12px', background: '#141414', borderBottom: '1px solid #262626', display: 'flex', gap: 6, alignItems: 'center', justifyContent: 'space-between' }}>
                  <div style={{ display: 'flex', gap: 6 }}>
                    <button
                      onClick={() => selectAllRules(filtered.map(r => r.id || r.rule_id))}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        fontSize: 10,
                        padding: '3px 7px',
                        borderRadius: 3,
                        border: '1px solid #333',
                        background: allFilteredSelected ? '#2563eb' : '#262626',
                        color: '#fff',
                        cursor: 'pointer',
                        fontWeight: 500,
                      }}
                    >
                      <CheckSquare size={12} />
                      <span>全選 ({filtered.length})</span>
                    </button>
                    <button
                      onClick={() => deselectAllRules(filtered.map(r => r.id || r.rule_id))}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        fontSize: 10,
                        padding: '3px 7px',
                        borderRadius: 3,
                        border: '1px solid #333',
                        background: '#262626',
                        color: '#cbd5e1',
                        cursor: 'pointer',
                        fontWeight: 500,
                      }}
                    >
                      <Square size={12} />
                      <span>取消全選</span>
                    </button>
                    <button
                      onClick={handleResetToDefault}
                      title="重設為預設核心特徵勾選（同特徵圖層）"
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        fontSize: 10,
                        padding: '3px 7px',
                        borderRadius: 3,
                        border: '1px solid #3b82f6',
                        background: '#1e3a8a',
                        color: '#93c5fd',
                        cursor: 'pointer',
                        fontWeight: 600,
                      }}
                    >
                      <RotateCcw size={11} />
                      <span>回復預設</span>
                    </button>
                  </div>
                  <span style={{ fontSize: 10, color: '#737373' }}>
                    顯示 {filtered.length} 條規則
                  </span>
                </div>

                {/* Search & Category Tabs */}
                <div style={{ padding: '6px 12px', background: '#141414' }}>
                  <input
                    type="text"
                    value={ruleSearch}
                    onChange={(e) => setRuleSearch(e.target.value)}
                    placeholder="搜尋標註規則、軸徑、階梯、公差..."
                    style={{ width: '100%', boxSizing: 'border-box', padding: '5px 8px', background: '#1f1f1f', border: '1px solid #333', borderRadius: 4, color: '#f5f5f5', fontSize: 11 }}
                  />
                </div>

                <div style={{ padding: '0 12px 6px 12px', display: 'flex', flexWrap: 'wrap', gap: 3, background: '#141414' }}>
                  {[
                    { id: 'ALL', label: '全部' },
                    { id: 'datum', label: '基準/中心線' },
                    { id: 'step', label: '階梯段長' },
                    { id: 'shaft', label: '配合軸徑' },
                    { id: 'groove', label: '卡簧/凹槽' },
                    { id: 'chamfer', label: '倒角' },
                    { id: 'fillet', label: '圓角' },
                    { id: 'hole', label: '孔洞' },
                    { id: 'overall', label: '外框' },
                    { id: 'pattern', label: '孔群' },
                    { id: 'thickness', label: '壁厚' },
                  ].map(tab => (
                    <button
                      key={tab.id}
                      onClick={() => setRuleFilter(tab.id)}
                      style={{
                        fontSize: 10,
                        padding: '2px 6px',
                        borderRadius: 3,
                        border: 'none',
                        cursor: 'pointer',
                        background: ruleFilter === tab.id ? '#2563eb' : '#262626',
                        color: ruleFilter === tab.id ? '#fff' : '#a3a3a3',
                        fontWeight: ruleFilter === tab.id ? 700 : 500
                      }}
                    >
                      {tab.label}
                    </button>
                  ))}
                </div>

                {/* Rule Customization List */}
                <div style={{ flex: 1, overflowY: 'auto', padding: '0 12px 10px 12px', display: 'flex', flexDirection: 'column', gap: 6, background: '#0f0f0f' }}>
                  {(isLoadingFeatures || isLoadingCandidateRules) ? (
                    <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 10, padding: 30 }}>
                      <Loader2 size={24} color="#3b82f6" className="animate-spin" />
                      <span style={{ fontSize: 12, color: '#f5f5f5', fontWeight: 600 }}>正在載入標註規則幾何...</span>
                      <span style={{ fontSize: 10, color: '#737373' }}>分析尺寸候選特徵中</span>
                    </div>
                  ) : filtered.length === 0 ? (
                    <div style={{ padding: 24, textAlign: 'center', color: '#737373', fontSize: 12 }}>
                      未找到符合條件的規則
                    </div>
                  ) : (
                    filtered.map((rule, idx) => {
                      const rId = rule.rule_id || rule.id;
                      const isSelected = selectedRuleIds.has(rId);
                      const renderEligible = rule.render_eligible !== false;
                      const isHovered = hoveredFeatureId === rId;
                      const isFocused = focusedFeatureId === rId;
                      const isExpanded = expandedRuleIds.has(rId);
                      const cat = (rule.category || rule.type || '').toLowerCase();
                      const cfg = ruleConfig[rId] || {};
                      const rec = aiRecommendations[rId];
                      const externalPrediction = externalPredictionsByRule[rId];
                      const recommendedSource = rec?.tier_level === 'TIER_0_ENGINEER_PREFERENCE' ? 'ENGINEER_PERSONAL' : 'HISTORICAL_RAG';
                      const selectedToleranceSource = cfg.tolerance_source
                        || (rec && !['TIER_REVIEW_CANDIDATE', 'NOT_APPLICABLE'].includes(rec.tier_level) ? recommendedSource : 'MANUAL');
                       const rawSides = cfg.sides || cfg.side || rule.sides || rule.side || ['BOTTOM'];
                      const currentSides: string[] = Array.isArray(rawSides) ? rawSides : [rawSides];
                      const currentViews = cfg.views || rule.target_views || rule.views || ['front', 'top', 'right'];

                      let badgeBg = '#262626';
                      let badgeColor = '#a3a3a3';
                      if (cat.includes('shaft') || cat.includes('boss') || cat.includes('journal')) { badgeBg = '#1e3a8a'; badgeColor = '#60a5fa'; }
                      else if (cat.includes('groove') || cat.includes('slot') || cat.includes('torus')) { badgeBg = '#4c1d95'; badgeColor = '#c084fc'; }
                      else if (cat.includes('cone') || cat.includes('chamfer') || cat.includes('taper')) { badgeBg = '#713f12'; badgeColor = '#facc15'; }
                      else if (cat.includes('step')) { badgeBg = '#7c2d12'; badgeColor = '#fb923c'; }
                      else if (cat.includes('fillet') || cat.includes('round')) { badgeBg = '#831843'; badgeColor = '#f472b6'; }
                      else if (cat.includes('hole')) { badgeBg = '#065f46'; badgeColor = '#34d399'; }
                      else if (cat.includes('datum') || cat.includes('axis')) { badgeBg = '#0e7490'; badgeColor = '#67e8f9'; }
                      else if (cat.includes('overall') || cat.includes('bbox')) { badgeBg = '#262626'; badgeColor = '#9ca3af'; }
                      else if (cat.includes('pattern') || cat.includes('pcd')) { badgeBg = '#312e81'; badgeColor = '#a5b4fc'; }
                      else if (cat.includes('thickness') || cat.includes('wall')) { badgeBg = '#14532d'; badgeColor = '#86efac'; }

                      return (
                        <div
                          key={rId || idx}
                          data-rule-id={rId}
                          ref={(element) => { ruleCardRefs.current[rId] = element; }}
                          onMouseEnter={() => setHoveredFeatureId(rId)}
                          onMouseLeave={() => setHoveredFeatureId(null)}
                          style={{
                            padding: '8px 10px',
                            background: isHovered || isFocused ? '#1f2937' : isSelected ? '#172554' : '#171717',
                            borderRadius: 4,
                            border: `1px solid ${isFocused ? '#fbbf24' : isHovered ? '#3b82f6' : isSelected ? '#2563eb' : '#262626'}`,
                            boxShadow: isFocused ? '0 0 0 2px rgba(251, 191, 36, 0.2)' : 'none',
                            transition: 'all 0.12s ease',
                            display: 'flex',
                            flexDirection: 'column',
                            gap: 6,
                          }}
                        >
                          {/* Header Row: Checkbox + Rule ID + Category Badge + AI Tier Badge */}
                          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                            <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: renderEligible ? 'pointer' : 'not-allowed', flex: 1, minWidth: 0 }}>
                              <input
                                type="checkbox"
                                checked={isSelected}
                                onChange={() => toggleRule(rId)}
                                disabled={!renderEligible}
                                style={{ cursor: renderEligible ? 'pointer' : 'not-allowed', accentColor: '#2563eb', width: 14, height: 14, flexShrink: 0, opacity: renderEligible ? 1 : 0.45 }}
                              />
                              <span style={{ fontWeight: 600, color: isSelected ? '#f5f5f5' : '#737373', fontSize: 12, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                {rId}
                              </span>
                            </label>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexShrink: 0 }}>
                              {!renderEligible && (
                                <span style={{ fontSize: 9, padding: '2px 5px', borderRadius: 3, background: '#422006', color: '#fbbf24', border: '1px solid #92400e', fontWeight: 600 }}>
                                  候選預覽
                                </span>
                              )}
                              {rec && (
                                <span
                                  style={{
                                    fontSize: 9,
                                    padding: '2px 5px',
                                    borderRadius: 3,
                                    background: rec.tier_level === 'TIER_0_ENGINEER_PREFERENCE' ? '#3f2b0b' : (rec.tier_level === 'TIER_1_RAG_MATCH' ? '#064e3b' : (rec.tier_level === 'TIER_2_RULE_INFERENCE' ? '#1e3a8a' : (rec.tier_level === 'TIER_REVIEW_CANDIDATE' ? '#422006' : '#262626'))),
                                    color: rec.tier_level === 'TIER_0_ENGINEER_PREFERENCE' ? '#fbbf24' : (rec.tier_level === 'TIER_1_RAG_MATCH' ? '#6ee7b7' : (rec.tier_level === 'TIER_2_RULE_INFERENCE' ? '#93c5fd' : (rec.tier_level === 'TIER_REVIEW_CANDIDATE' ? '#fbbf24' : '#a3a3a3'))),
                                    border: `1px solid ${rec.tier_level === 'TIER_0_ENGINEER_PREFERENCE' ? '#a16207' : (rec.tier_level === 'TIER_1_RAG_MATCH' ? '#047857' : (rec.tier_level === 'TIER_2_RULE_INFERENCE' ? '#2563eb' : (rec.tier_level === 'TIER_REVIEW_CANDIDATE' ? '#b45309' : '#404040')))}`,
                                    fontWeight: 600,
                                  }}
                                >
                                  {rec.tier_level === 'TIER_0_ENGINEER_PREFERENCE' ? `個人 ${(rec.confidence * 100).toFixed(0)}%` : (rec.tier_level === 'TIER_1_RAG_MATCH' ? `RAG ${(rec.confidence * 100).toFixed(0)}%` : (rec.tier_level === 'TIER_2_RULE_INFERENCE' ? `推論 ${(rec.confidence * 100).toFixed(0)}%` : (rec.tier_level === 'TIER_REVIEW_CANDIDATE' ? `候選 ${(rec.confidence * 100).toFixed(0)}%` : (rec.tier_level === 'NOT_APPLICABLE' ? '不適用' : '保底'))))}
                                </span>
                              )}
                              <span style={{ fontSize: 9, padding: '2px 6px', borderRadius: 3, background: badgeBg, color: badgeColor, fontWeight: 500 }}>
                                {rule.category || rule.type || rule.dim_type}
                              </span>
                              <button
                                type="button"
                                onClick={() => toggleRuleDetails(rId)}
                                title={isExpanded ? '收合特徵設定' : '展開特徵設定'}
                                style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', width: 22, height: 22, border: '1px solid #404040', borderRadius: 3, background: '#262626', color: '#d4d4d4', cursor: 'pointer', padding: 0 }}
                              >
                                {isExpanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                              </button>
                            </div>
                          </div>

                          {/* Rule Name */}
                          <div style={{ fontWeight: 500, color: isSelected ? '#93c5fd' : '#a3a3a3', fontSize: 11, paddingLeft: 22 }}>
                            {rule.name}
                          </div>

                          {isExpanded && (
                            <>
                          {/* AI Recommendation Reasoning Banner */}
                          {rec && (
                            <div style={{ marginLeft: 22, background: '#131b26', border: '1px solid #1e3a8a', borderRadius: 4, padding: '6px 8px', display: 'flex', flexDirection: 'column', gap: 3 }}>
                              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                                  <Cpu size={11} color="#60a5fa" />
                                  <span style={{ fontSize: 10, fontWeight: 700, color: '#93c5fd' }}>
                                    {rec.inferred_role ? `[${rec.inferred_role}] ` : ''}
                                    尺寸 {Number(rec.nominal_value || 0).toFixed(2)} · 公差：{rec.recommended_mode === 'NONE' ? '沿用圖面一般公差' : rec.formatted_display}
                                  </span>
                                </div>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                                  <span style={{ fontSize: 9, color: rec.confidence >= 0.85 ? '#34d399' : '#93c5fd', fontWeight: 600 }}>
                                    {(rec.confidence * 100).toFixed(0)}% 信心度
                                  </span>
                                  <span style={{ fontSize: 9, color: '#cbd5e1', border: '1px solid #334155', borderRadius: 3, padding: '1px 5px', background: '#171717' }}>
                                    查找 {rec.retrieval_trace?.retrieved_case_count || 0}／同產品族 {rec.retrieval_trace?.same_family_candidate_count || 0}／語意相容 {rec.retrieval_trace?.compatible_case_count || 0}／待驗證 {rec.retrieval_trace?.unverified_candidate_count || 0}
                                  </span>
                                </div>
                              </div>
                              <div style={{ fontSize: 10, color: '#cbd5e1', lineHeight: 1.35 }}>
                                {rec.reasoning_description}
                              </div>
                              {rec.engineer_placement_recommendation && (
                                <div style={{ fontSize: 9, color: '#fbbf24', borderTop: '1px solid #334155', paddingTop: 4 }}>
                                  個人標註位置：{[
                                    rec.engineer_placement_recommendation.preferred_view,
                                    rec.engineer_placement_recommendation.side,
                                    rec.engineer_placement_recommendation.baseline,
                                    typeof rec.engineer_placement_recommendation.offset === 'number'
                                      ? `偏移 ${rec.engineer_placement_recommendation.offset} mm`
                                      : null,
                                  ].filter(Boolean).join(' / ')}
                                  {' · '}{rec.engineer_placement_recommendation.source === 'ENGINEER_HISTORY' ? `依 ${rec.engineer_placement_recommendation.support_count} 筆個人案例` : '依個人設定'}
                                </div>
                              )}
                              <div style={{ fontSize: 9, color: '#94a3b8' }}>
                                {rec.retrieval_trace?.decision_source === 'HISTORICAL_CASE'
                                  ? `決策來源：已採用歷史案例 ${rec.retrieval_trace?.adopted_case_id || ''}，已套用 ${formatHistoricalTolerance(rec.tolerance_config)}${rec.retrieval_trace?.adoption_reason === 'SAME_FAMILY_EXACT_SEMANTIC_AND_NOMINAL' ? '（同產品族、同特徵語意、名目尺寸一致）' : ''}`
                                  : rec.retrieval_trace?.decision_source === 'REVIEW_CANDIDATE'
                                    ? `決策來源：待驗證候選 ${rec.retrieval_trace?.review_candidate_case_id || ''}；${rec.retrieval_trace?.review_candidate_nominal_transfer_compatible ? '名目尺寸相容' : '名目尺寸不同'}，需查看原始圖面後人工採用`
                                  : rec.retrieval_trace?.decision_source === 'RULE_WITH_CASE_CONTEXT'
                                    ? `決策來源：規則推論；案例 ${rec.retrieval_trace?.context_case_id || ''} 僅供情境參考`
                                    : '決策來源：一般規則；未採用任何歷史案例'}
                              </div>
                              {rec.alternatives?.length > 0 && <div style={{ border: '1px solid #78350f', borderRadius: 4, padding: 7, fontSize: 10 }}>
                                <div style={{ color: '#fbbf24', marginBottom: 6 }}>同一量測存在互斥公差，請核對來源用途後明確採用。</div>
                                {rec.alternatives.map((option: any, index: number) => <button key={index} type="button" onClick={() => updateRuleConfig(rId, { tolerance_config: option.tolerance_config, tolerance: formatHistoricalTolerance(option.tolerance_config), tolerance_source: 'MANUAL' })}
                                  style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#ddd', padding: 5, marginRight: 5 }}>採用方案 {index + 1}：{formatHistoricalTolerance(option.tolerance_config)}</button>)}
                              </div>}
                              {rec.evidence_cases && rec.evidence_cases.length > 0 && (
                                <div style={{ display: 'flex', flexDirection: 'column', gap: 4, marginTop: 3 }}>
                                  <div style={{ fontSize: 9, color: '#94a3b8', fontWeight: 700 }}>查找案例與相似原因</div>
                                  {rec.evidence_cases.slice(0, 6).map((evidence: any, index: number) => {
                                    const breakdown = evidence.score_breakdown || {};
                                    const percent = Math.round((evidence.similarity || 0) * 100);
                                    const reasons = [
                                      `產品族 ${Math.round((breakdown.product_family || 0) * 100)}%`,
                                      `特徵 ${Math.round((breakdown.feature_type || 0) * 100)}%`,
                                      `直徑 ${Math.round((breakdown.diameter || 0) * 100)}%`,
                                      `長度 ${Math.round((breakdown.length || 0) * 100)}%`,
                                      `功能角色 ${Math.round((breakdown.functional_role || 0) * 100)}%`,
                                      `鄰接關係 ${Math.round((breakdown.topology || 0) * 100)}%`,
                                    ];
                                    const evidenceTolerance = formatHistoricalTolerance(evidence.tolerance_config || {});
                                    return (
                                      <button
                                        key={`${evidence.case_id}-${index}`}
                                        type="button"
                                        disabled={!evidence.has_source_drawing}
                                        onClick={(event) => {
                                          event.stopPropagation();
                                          if (!evidence.drawing_urls) return;
                                          setEvidenceViewer({
                                            caseId: evidence.case_id,
                                            modelName: evidence.source_model || evidence.drawing,
                                            pdfUrl: evidence.drawing_urls.pdf,
                                            svgUrl: evidence.drawing_urls.svg,
                                            mode: 'pdf',
                                          });
                                        }}
                                        title={evidence.has_source_drawing ? '開啟此案例的原始 PDF／圖面' : '此案例沒有可追溯的原始圖面'}
                                        style={{ width: '100%', textAlign: 'left', background: '#171717', border: `1px solid ${evidence.used_for_decision ? '#047857' : (evidence.used_as_context ? '#1d4ed8' : '#334155')}`, borderRadius: 3, padding: '5px 6px', cursor: evidence.has_source_drawing ? 'pointer' : 'not-allowed', opacity: evidence.has_source_drawing ? 1 : 0.72 }}
                                      >
                                        <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, color: '#dbeafe', fontSize: 9, fontWeight: 600 }}>
                                          <span>{evidence.case_id} · {evidence.drawing || '未知圖面'} · {evidence.same_product_family ? '同產品族' : (evidence.product_family ? `跨產品族 ${evidence.product_family}` : '通用標準')}</span>
                                          <span style={{ display: 'flex', alignItems: 'center', gap: 4, color: evidence.used_for_decision ? '#6ee7b7' : (evidence.used_as_context ? '#93c5fd' : '#94a3b8') }}>
                                            {evidence.used_for_decision ? '已採用' : (evidence.engineer_review_required ? '低信賴候選・需確認' : (evidence.used_as_context ? '規則參考' : (!evidence.decision_eligible ? '待驗證' : (evidence.dimension_compatible ? '候選' : '語意不符'))))} · {percent}%
                                            {evidence.has_source_drawing && <ExternalLink size={9} />}
                                          </span>
                                        </div>
                                        <div style={{ color: '#94a3b8', fontSize: 9, marginTop: 2 }}>
                                          {reasons.join(' · ')} · {evidence.verification_status || 'UNVERIFIED'}
                                        </div>
                                        <div style={{ color: evidence.used_for_decision ? '#6ee7b7' : '#cbd5e1', fontSize: 9, marginTop: 3, fontWeight: evidence.used_for_decision ? 700 : 500 }}>
                                          歷史公差：{evidenceTolerance}{evidence.used_for_decision ? ' · 已選用並套用' : ''}
                                        </div>
                                        <div style={{ color: evidence.has_source_drawing ? '#60a5fa' : '#64748b', fontSize: 9, marginTop: 3 }}>
                                          {evidence.has_source_drawing ? '點擊查看原始 PDF／向量圖' : '無可追溯原始圖面'}
                                        </div>
                                      </button>
                                    );
                                  })}
                                </div>
                              )}
                              {rec.evidence_sources && rec.evidence_sources.length > 0 && (
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: 2, paddingTop: 4, borderTop: '1px solid #1e293b' }}>
                                  <span style={{ fontSize: 9, color: '#64748b' }}>
                                    依據: {rec.evidence_sources.join(', ')}
                                  </span>
                                  <button
                                    type="button"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      handleSaveAsHistoricalCase(rId);
                                    }}
                                    title="將此審定公差存入歷史案例庫"
                                    style={{
                                      background: 'transparent',
                                      border: '1px solid #334155',
                                      borderRadius: 3,
                                      color: '#94a3b8',
                                      fontSize: 9,
                                      padding: '1px 5px',
                                      cursor: 'pointer',
                                      display: 'flex',
                                      alignItems: 'center',
                                      gap: 3
                                    }}
                                  >
                                    <Save size={9} />
                                    <span>存為案例</span>
                                  </button>
                                </div>
                              )}
                            </div>
                          )}

                          {(rec || externalPrediction) && (
                            <div style={{ marginLeft: 22, display: 'flex', gap: 5, alignItems: 'center' }}>
                              <span style={{ fontSize: 9, color: '#737373' }}>採用來源:</span>
                              {rec && rec.tier_level !== 'NOT_APPLICABLE' && (
                                <button
                                  type="button"
                                  onClick={(event) => { event.stopPropagation(); applyToleranceSource(rId, 'HISTORICAL_RAG'); }}
                                  style={{ fontSize: 9, padding: '3px 7px', borderRadius: 3, cursor: 'pointer', border: `1px solid ${selectedToleranceSource === recommendedSource ? '#2563eb' : '#334155'}`, background: selectedToleranceSource === recommendedSource ? '#1e3a8a' : '#171717', color: selectedToleranceSource === recommendedSource ? '#bfdbfe' : '#94a3b8' }}
                                >
                                  {rec.tier_level === 'TIER_REVIEW_CANDIDATE' ? '採用候選公差（需人工確認）' : (recommendedSource === 'ENGINEER_PERSONAL' ? '個人歷史案例' : '公司歷史案例／工程規則')}
                                </button>
                              )}
                              {rec?.tier_level === 'TIER_REVIEW_CANDIDATE' && (() => {
                                const sourceEvidence = (rec.evidence_cases || []).find((item: any) => item.candidate_selected_for_review && item.has_source_drawing)
                                  || (rec.evidence_cases || []).find((item: any) => item.has_source_drawing);
                                return sourceEvidence ? (
                                  <button
                                    type="button"
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      setEvidenceViewer({
                                        caseId: sourceEvidence.case_id,
                                        modelName: sourceEvidence.source_model || sourceEvidence.drawing,
                                        pdfUrl: sourceEvidence.drawing_urls.pdf,
                                        svgUrl: sourceEvidence.drawing_urls.svg,
                                        mode: 'pdf',
                                      });
                                    }}
                                    style={{ fontSize: 9, padding: '3px 7px', borderRadius: 3, cursor: 'pointer', border: '1px solid #2563eb', background: '#172554', color: '#bfdbfe' }}
                                  >
                                    查看候選原始圖面
                                  </button>
                                ) : null;
                              })()}
                              {externalPrediction && (
                                <button
                                  type="button"
                                  onClick={(event) => { event.stopPropagation(); applyToleranceSource(rId, 'EXTERNAL_NEURAL_MODEL'); }}
                                  style={{ fontSize: 9, padding: '3px 7px', borderRadius: 3, cursor: 'pointer', border: `1px solid ${selectedToleranceSource === 'EXTERNAL_NEURAL_MODEL' ? '#2563eb' : '#334155'}`, background: selectedToleranceSource === 'EXTERNAL_NEURAL_MODEL' ? '#1e3a8a' : '#171717', color: selectedToleranceSource === 'EXTERNAL_NEURAL_MODEL' ? '#dbeafe' : '#94a3b8' }}
                                >
                                  神經網路預測
                                </button>
                              )}
                            </div>
                          )}

                          {externalPrediction && (
                            <div style={{ marginLeft: 22, background: '#131b26', border: '1px solid #1e3a8a', borderRadius: 4, padding: '6px 8px', display: 'flex', flexDirection: 'column', gap: 3 }}>
                              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                                <span style={{ fontSize: 10, color: '#dbeafe', fontWeight: 700 }}>
                                  神經模型預測 · {externalPrediction.formatted_display || externalPrediction.predicted_mode || '未提供顯示值'}
                                </span>
                                <span style={{ fontSize: 9, color: '#93c5fd', fontWeight: 600 }}>
                                  {Math.round((externalPrediction.confidence || 0) * 100)}% 模型信心
                                </span>
                              </div>
                              <div style={{ fontSize: 9, color: '#93c5fd' }}>
                                {externalPredictionMeta?.provider} / {externalPredictionMeta?.model_name} {externalPredictionMeta?.model_version}
                              </div>
                              {(externalPrediction.explanation || []).length > 0 && (
                                <div style={{ fontSize: 9, color: '#d4d4d8', lineHeight: 1.4 }}>
                                  {(externalPrediction.explanation || []).join('；')}
                                </div>
                              )}
                              {(externalPrediction.warnings || []).length > 0 && (
                                <div style={{ fontSize: 9, color: '#fbbf24', lineHeight: 1.4 }}>
                                  注意：{(externalPrediction.warnings || []).join('；')}
                                </div>
                              )}
                              {Object.keys(externalPrediction.input_features || {}).length > 0 && (
                                <div style={{ fontSize: 9, color: '#a3a3a3', lineHeight: 1.4, wordBreak: 'break-word' }}>
                                  模型輸入摘要：{JSON.stringify(externalPrediction.input_features)}
                                </div>
                              )}
                              {Object.keys(externalPrediction.uncertainty || {}).length > 0 && (
                                <div style={{ fontSize: 9, color: '#a3a3a3', lineHeight: 1.4, wordBreak: 'break-word' }}>
                                  不確定性：{JSON.stringify(externalPrediction.uncertainty)}
                                </div>
                              )}
                              <div style={{ fontSize: 9, color: '#a1a1aa' }}>
                                此結果為獨立模型輸出，不代表已由歷史案例或 STEP 幾何核實。
                              </div>
                            </div>
                          )}

                          {/* Annotation Customization Controls (Multi-View, Multi-Side, Tolerance) */}
                          {isSelected && (
                            <div style={{ marginLeft: 22, display: 'flex', flexDirection: 'column', gap: 6, background: '#121212', padding: '6px 8px', borderRadius: 4, border: '1px solid #262626' }}>
                              {/* Multi-View Selection Toggles */}
                              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                <span style={{ fontSize: 10, color: '#737373', width: 48 }}>標註視圖:</span>
                                <div style={{ display: 'flex', gap: 4 }}>
                                  {[
                                    { id: 'front', label: '正視圖' },
                                    { id: 'top', label: '俯視圖' },
                                    { id: 'right', label: '側視圖' },
                                  ].map(v => {
                                    const isViewActive = currentViews.includes(v.id);
                                    return (
                                      <button
                                        key={v.id}
                                        type="button"
                                        aria-label={`標註視圖 ${v.id}`}
                                        aria-pressed={isViewActive}
                                        disabled={!isViewActive && candidateEngine === 'experimental_v026' && !!rule.supported_views && !rule.supported_views.includes(v.id)}
                                        title={candidateEngine === 'experimental_v026' && !!rule.supported_views && !rule.supported_views.includes(v.id) ? '此尺寸在該視圖無法以真實長度或既有幾何契約繪製' : v.label}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          const nextViews = isViewActive
                                            ? currentViews.filter((x: string) => x !== v.id)
                                            : [...currentViews, v.id];
                                          updateRuleConfig(rId, { views: nextViews, target_views: nextViews, preferred_view: nextViews[0] || v.id });
                                        }}
                                        style={{
                                          fontSize: 10,
                                          padding: '2px 6px',
                                          borderRadius: 3,
                                          border: isViewActive ? '1px solid #2563eb' : '1px solid #333',
                                          background: isViewActive ? '#1e3a8a' : '#1f1f1f',
                                          color: isViewActive ? '#93c5fd' : '#737373',
                                          cursor: 'pointer',
                                          fontWeight: isViewActive ? 600 : 400,
                                        }}
                                      >
                                        {isViewActive ? '✓ ' : ''}{v.label}
                                      </button>
                                    );
                                  })}
                                </div>
                              </div>

                              {/* Multi-Side Selection Toggles (複選側向) */}
                              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                <span style={{ fontSize: 10, color: '#737373', width: 48 }}>標註側向:</span>
                                <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                                  {[
                                    { id: 'BOTTOM', label: '底部' },
                                    { id: 'TOP', label: '頂部' },
                                    { id: 'LEFT', label: '左側' },
                                    { id: 'RIGHT', label: '右側' },
                                  ].map(s => {
                                    const isSideActive = currentSides.includes(s.id);
                                    return (
                                      <button
                                        key={s.id}
                                        type="button"
                                        aria-label={`標註側向 ${s.id}`}
                                        aria-pressed={isSideActive}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          const nextSides = isSideActive
                                            ? currentSides.filter((x: string) => x !== s.id)
                                            : [...currentSides, s.id];
                                          updateRuleConfig(rId, { sides: nextSides, side: nextSides[0] || 'BOTTOM' });
                                        }}
                                        style={{
                                          fontSize: 10,
                                          padding: '2px 6px',
                                          borderRadius: 3,
                                          border: isSideActive ? '1px solid #2563eb' : '1px solid #333',
                                          background: isSideActive ? '#1e3a8a' : '#1f1f1f',
                                          color: isSideActive ? '#93c5fd' : '#737373',
                                          cursor: 'pointer',
                                          fontWeight: isSideActive ? 600 : 400,
                                        }}
                                      >
                                        {isSideActive ? '✓ ' : ''}{s.label}
                                      </button>
                                    );
                                  })}
                                </div>
                              </div>

                              {/* Tolerance Configuration (公差設定與配合代號選擇) */}
                              <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                  <span style={{ fontSize: 10, color: '#737373', width: 48 }}>公差設定:</span>
                                  {(() => {
                                    const currentTolConfig = cfg.tolerance_config || rule.tolerance_config || { mode: 'NONE' };
                                    const tolMode = currentTolConfig.mode || 'NONE';
                                    const fitClass = currentTolConfig.fit_class || 'h6';
                                    const selectValue = tolMode === 'FIT' ? fitClass : (tolMode === 'GROOVE' ? 'GROOVE' : (tolMode === 'CUSTOM_SYMMETRIC' ? 'CUSTOM_SYMMETRIC' : (tolMode === 'CUSTOM_LIMITS' ? 'CUSTOM_LIMITS' : 'NONE')));

                                    return (
                                      <select
                                        value={selectValue}
                                        onChange={(e) => {
                                          const val = e.target.value;
                                          if (val === 'NONE') {
                                            updateRuleConfig(rId, { tolerance_config: { mode: 'NONE' }, tolerance: '', tolerance_source: 'MANUAL' });
                                          } else if (val === 'GROOVE') {
                                            updateRuleConfig(rId, { tolerance_config: { mode: 'GROOVE', upper_dev: 0.040, lower_dev: 0.000 }, tolerance: '(+0.040/0.000)', tolerance_source: 'MANUAL' });
                                          } else if (val === 'CUSTOM_SYMMETRIC') {
                                            updateRuleConfig(rId, { tolerance_config: { mode: 'CUSTOM_SYMMETRIC', dev: currentTolConfig.dev ?? 0.05 }, tolerance: `±${currentTolConfig.dev ?? 0.05}`, tolerance_source: 'MANUAL' });
                                          } else if (val === 'CUSTOM_LIMITS') {
                                            updateRuleConfig(rId, { tolerance_config: { mode: 'CUSTOM_LIMITS', upper_dev: currentTolConfig.upper_dev ?? 0.02, lower_dev: currentTolConfig.lower_dev ?? -0.01 }, tolerance: `(+${currentTolConfig.upper_dev ?? 0.02}/${currentTolConfig.lower_dev ?? -0.01})`, tolerance_source: 'MANUAL' });
                                          } else {
                                            const isHole = cat.includes('hole') || val.startsWith('H') || val.startsWith('P') || val.startsWith('JS');
                                            updateRuleConfig(rId, { tolerance_config: { mode: 'FIT', fit_class: val, is_hole: isHole }, tolerance: val, tolerance_source: 'MANUAL' });
                                          }
                                        }}
                                        style={{
                                          flex: 1,
                                          background: '#1f1f1f',
                                          border: '1px solid #333',
                                          borderRadius: 3,
                                          color: tolMode !== 'NONE' ? '#facc15' : '#a3a3a3',
                                          fontSize: 10,
                                          padding: '3px 6px',
                                          cursor: 'pointer',
                                          fontWeight: tolMode !== 'NONE' ? 600 : 400
                                        }}
                                      >
                                        <option value="NONE">無公差 (未注 ISO 2768-m)</option>
                                        {(cat.includes('groove') || rId.includes('groove')) && (
                                          <option value="GROOVE">JIS 卡簧槽標準 (+0.040 / 0.000)</option>
                                        )}
                                        <optgroup label="ISO 286 配合公差">
                                          <option value="h6">h6 — 軸承/精密滑動配合</option>
                                          <option value="p6">p6 — 輪轂過盈壓配</option>
                                          <option value="g6">g6 — 滑動間隙配合</option>
                                          <option value="js6">js6 — 軸向對稱過渡配合</option>
                                          <option value="h11">h11 — 自由外徑/卡簧槽</option>
                                          <option value="H7">H7 — 基準孔精密配合</option>
                                          <option value="H8">H8 — 基準孔一般配合</option>
                                        </optgroup>
                                        <optgroup label="自訂數值偏差">
                                          <option value="CUSTOM_SYMMETRIC">自訂對稱偏差 (±)</option>
                                          <option value="CUSTOM_LIMITS">自訂極限偏差 (+ / -)</option>
                                        </optgroup>
                                      </select>
                                    );
                                  })()}
                                </div>

                                {(() => {
                                  const currentTolConfig = cfg.tolerance_config || rule.tolerance_config || { mode: 'NONE' };
                                  if (currentTolConfig.mode === 'CUSTOM_SYMMETRIC') {
                                    return (
                                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, paddingLeft: 54 }}>
                                        <span style={{ fontSize: 10, color: '#737373' }}>對稱偏差 ±:</span>
                                        <input
                                          type="number"
                                          step="0.01"
                                          value={currentTolConfig.dev !== undefined ? currentTolConfig.dev : 0.05}
                                          onChange={(e) => {
                                            const val = parseFloat(e.target.value) || 0.0;
                                            updateRuleConfig(rId, { tolerance_config: { ...currentTolConfig, mode: 'CUSTOM_SYMMETRIC', dev: val }, tolerance: `±${val}`, tolerance_source: 'MANUAL' });
                                          }}
                                          style={{ width: 60, background: '#1f1f1f', border: '1px solid #333', borderRadius: 3, color: '#facc15', fontSize: 10, padding: '2px 6px' }}
                                        />
                                        <span style={{ fontSize: 10, color: '#737373' }}>mm</span>
                                      </div>
                                    );
                                  }
                                  if (currentTolConfig.mode === 'CUSTOM_LIMITS') {
                                    return (
                                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, paddingLeft: 54 }}>
                                        <span style={{ fontSize: 10, color: '#737373' }}>上:</span>
                                        <input
                                          type="number"
                                          step="0.005"
                                          value={currentTolConfig.upper_dev !== undefined ? currentTolConfig.upper_dev : 0.02}
                                          onChange={(e) => {
                                            const val = parseFloat(e.target.value) || 0.0;
                                            const low = currentTolConfig.lower_dev !== undefined ? currentTolConfig.lower_dev : -0.01;
                                            updateRuleConfig(rId, { tolerance_config: { ...currentTolConfig, mode: 'CUSTOM_LIMITS', upper_dev: val, lower_dev: low }, tolerance: `(+${val}/${low})`, tolerance_source: 'MANUAL' });
                                          }}
                                          style={{ width: 50, background: '#1f1f1f', border: '1px solid #333', borderRadius: 3, color: '#4ade80', fontSize: 10, padding: '2px 6px' }}
                                        />
                                        <span style={{ fontSize: 10, color: '#737373' }}>下:</span>
                                        <input
                                          type="number"
                                          step="0.005"
                                          value={currentTolConfig.lower_dev !== undefined ? currentTolConfig.lower_dev : -0.01}
                                          onChange={(e) => {
                                            const val = parseFloat(e.target.value) || 0.0;
                                            const up = currentTolConfig.upper_dev !== undefined ? currentTolConfig.upper_dev : 0.02;
                                            updateRuleConfig(rId, { tolerance_config: { ...currentTolConfig, mode: 'CUSTOM_LIMITS', upper_dev: up, lower_dev: val }, tolerance: `(+${up}/${val})`, tolerance_source: 'MANUAL' });
                                          }}
                                          style={{ width: 50, background: '#1f1f1f', border: '1px solid #333', borderRadius: 3, color: '#f87171', fontSize: 10, padding: '2px 6px' }}
                                        />
                                        <span style={{ fontSize: 10, color: '#737373' }}>mm</span>
                                      </div>
                                    );
                                  }
                                  return null;
                                })()}
                              </div>
                            </div>
                          )}
                            </>
                          )}
                        </div>
                      );
                    })
                  )}
                </div>

                {/* Sticky Action Footer */}
                <div style={{ padding: '12px', background: '#141414', borderTop: '1px solid #262626' }}>
                  <button
                    onClick={handleRenderCustomDrawing}
                    disabled={isRenderingDrawing || selectedRuleIds.size === 0}
                    style={{
                      width: '100%',
                      background: selectedRuleIds.size > 0 ? '#2563eb' : '#262626',
                      color: '#fff',
                      border: 'none',
                      borderRadius: 4,
                      padding: '9px 0',
                      fontSize: 13,
                      fontWeight: 600,
                      cursor: selectedRuleIds.size > 0 ? 'pointer' : 'not-allowed',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      gap: 6,
                    }}
                  >
                    {isRenderingDrawing ? <Loader2 size={15} className="animate-spin" /> : <FileText size={15} />}
                    <span>{isRenderingDrawing ? '正在產出客製工程圖...' : `產出標註工程圖 (${selectedRuleIds.size} 規則)`}</span>
                  </button>
                </div>
              </div>
            );
          })() : (viewTab === 'features3d' || showFeatureLayer) ? (() => {
            const filtered = featureRecords.filter(f => {
              const type = (f.type || '').toLowerCase();
              const role = (f.role || '').toLowerCase();
              let matchType = true;
              if (featureFilter === 'hole') matchType = type.includes('hole');
              else if (featureFilter === 'shaft') matchType = type.includes('shaft') || role.includes('journal') || type.includes('groove');
              else if (featureFilter === 'groove') matchType = type.includes('groove') || role.includes('groove') || role.includes('relief');
              else if (featureFilter === 'fillet') matchType = type.includes('fillet') || type.includes('round');
              else if (featureFilter === 'cone') matchType = type.includes('cone') || type.includes('chamfer') || role.includes('chamfer') || role.includes('pilot');
              else if (featureFilter === 'step') matchType = type.includes('step') || role.includes('step');
              else if (featureFilter === 'thickness') matchType = type.includes('thickness') || type.includes('plane') || type.includes('datum');
              else if (featureFilter === 'pattern') matchType = type.includes('pattern');
              else if (featureFilter === 'projected') matchType = type.includes('projected');
              
              if (!matchType) return false;
              if (!featureSearch) return true;
              const q = featureSearch.toLowerCase();
              return (
                (f.id && f.id.toLowerCase().includes(q)) ||
                (f.name && f.name.toLowerCase().includes(q)) ||
                (f.role && f.role.toLowerCase().includes(q)) ||
                (f.type && f.type.toLowerCase().includes(q))
              );
            });

            const allFilteredSelected = filtered.length > 0 && filtered.every(f => selectedFeatureIds.has(f.id));

            return (
              <div style={{ display: 'flex', flexDirection: 'column', height: '100%', background: '#0b1120' }}>
                {/* Inspector Header */}
                <div style={{ height: 44, borderBottom: '1px solid #1e293b', background: '#0f172a', display: 'flex', alignItems: 'center', padding: '0 14px', justifyContent: 'space-between' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 700, color: '#38bdf8' }}>
                    <Layers size={16} />
                    <span>3D 特徵管理面板</span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    <span style={{ fontSize: 11, background: '#0284c7', color: '#fff', padding: '2px 8px', borderRadius: 10, fontWeight: 600 }}>
                      {selectedFeatureIds.size} / {featureRecords.length} 顯示
                    </span>
                  </div>
                </div>

                {/* Batch Action Bar */}
                <div style={{ padding: '8px 12px', background: '#0f172a', borderBottom: '1px solid #1e293b', display: 'flex', gap: 8, alignItems: 'center', justifyContent: 'space-between' }}>
                  <div style={{ display: 'flex', gap: 6 }}>
                    <button
                      onClick={() => selectAllFeatures(filtered.map(f => f.id))}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        fontSize: 11,
                        padding: '4px 8px',
                        borderRadius: 4,
                        border: '1px solid #0284c7',
                        background: allFilteredSelected ? '#0284c7' : '#1e293b',
                        color: '#fff',
                        cursor: 'pointer',
                        fontWeight: 600,
                      }}
                    >
                      <CheckSquare size={13} />
                      <span>全選 ({filtered.length})</span>
                    </button>
                    <button
                      onClick={() => deselectAllFeatures(filtered.map(f => f.id))}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        fontSize: 11,
                        padding: '4px 8px',
                        borderRadius: 4,
                        border: '1px solid #475569',
                        background: '#1e293b',
                        color: '#cbd5e1',
                        cursor: 'pointer',
                        fontWeight: 500,
                      }}
                    >
                      <Square size={13} />
                      <span>取消全選</span>
                    </button>
                  </div>
                  <span style={{ fontSize: 11, color: '#64748b' }}>
                    已篩選: {filtered.length} 筆
                  </span>
                </div>

                {/* Search Input */}
                <div style={{ padding: '8px 12px', background: '#0b1120' }}>
                  <input
                    type="text"
                    value={featureSearch}
                    onChange={(e) => setFeatureSearch(e.target.value)}
                    placeholder="搜尋特徵名稱、ID、直徑、尺寸..."
                    style={{ width: '100%', boxSizing: 'border-box', padding: '6px 10px', background: '#0f172a', border: '1px solid #334155', borderRadius: 6, color: '#f8fafc', fontSize: 11 }}
                  />
                </div>

                {/* Category Filter Pills */}
                <div style={{ padding: '0 12px 8px 12px', display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                  {[
                    { id: 'ALL', label: '全部' },
                    { id: 'shaft', label: '軸/配合段' },
                    { id: 'groove', label: '卡簧/凹槽' },
                    { id: 'cone', label: '倒角/錐面' },
                    { id: 'step', label: '階梯/段差' },
                    { id: 'fillet', label: '圓角' },
                    { id: 'hole', label: '孔洞' },
                    { id: 'thickness', label: '壁厚/基準' },
                    { id: 'pattern', label: '孔群' },
                  ].map(tab => (
                    <button
                      key={tab.id}
                      onClick={() => setFeatureFilter(tab.id)}
                      style={{
                        fontSize: 10,
                        padding: '2px 7px',
                        borderRadius: 4,
                        border: 'none',
                        cursor: 'pointer',
                        background: featureFilter === tab.id ? '#0284c7' : '#1e293b',
                        color: featureFilter === tab.id ? '#fff' : '#94a3b8',
                        fontWeight: featureFilter === tab.id ? 700 : 500
                      }}
                    >
                      {tab.label}
                    </button>
                  ))}
                </div>

                {/* Feature Items Scrollable List */}
                <div style={{ flex: 1, overflowY: 'auto', padding: '0 12px 12px 12px', display: 'flex', flexDirection: 'column', gap: 6 }}>
                  {isLoadingFeatures ? (
                    <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 10, padding: 30 }}>
                      <Loader2 size={28} color="#38bdf8" className="animate-spin" />
                      <span style={{ fontSize: 12, color: '#f8fafc', fontWeight: 600 }}>正在載入 3D 特徵幾何...</span>
                      <span style={{ fontSize: 10, color: '#64748b' }}>分析零件拓撲結構中</span>
                    </div>
                  ) : filtered.length === 0 ? (
                    <div style={{ padding: 24, textAlign: 'center', color: '#64748b', fontSize: 12 }}>
                      未找到符合條件的特徵
                    </div>
                  ) : (
                    filtered.map((feature, idx) => {
                      const isSelected = selectedFeatureIds.has(feature.id);
                      const isHovered = hoveredFeatureId === feature.id;
                      const fType = (feature.type || '').toLowerCase();

                      let badgeBg = '#334155';
                      let badgeColor = '#94a3b8';
                      if (fType.includes('journal') || fType.includes('shaft')) { badgeBg = '#1e3a8a'; badgeColor = '#60a5fa'; }
                      else if (fType.includes('groove') || fType.includes('slot')) { badgeBg = '#581c87'; badgeColor = '#c084fc'; }
                      else if (fType.includes('cone') || fType.includes('chamfer')) { badgeBg = '#713f12'; badgeColor = '#facc15'; }
                      else if (fType.includes('step')) { badgeBg = '#7c2d12'; badgeColor = '#fb923c'; }
                      else if (fType.includes('fillet')) { badgeBg = '#831843'; badgeColor = '#f472b6'; }
                      else if (fType.includes('hole')) { badgeBg = '#065f46'; badgeColor = '#34d399'; }
                      else if (fType.includes('thickness') || fType.includes('plane')) { badgeBg = '#374151'; badgeColor = '#9ca3af'; }
                      else if (fType.includes('pattern')) { badgeBg = '#4c1d95'; badgeColor = '#e9d5ff'; }

                      return (
                        <div
                        key={feature.id || idx}
                        onMouseEnter={() => setHoveredFeatureId(feature.id)}
                        onMouseLeave={() => setHoveredFeatureId(null)}
                        style={{
                          padding: '8px 10px',
                          background: isHovered ? '#1e293b' : '#0f172a',
                          borderRadius: 6,
                          border: `1px solid ${isHovered ? '#38bdf8' : isSelected ? '#1e3a8a' : '#1e293b'}`,
                          transition: 'all 0.15s ease',
                          display: 'flex',
                          flexDirection: 'column',
                          gap: 4,
                        }}
                      >
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer', flex: 1 }}>
                            <input
                              type="checkbox"
                              checked={isSelected}
                              onChange={() => toggleFeature(feature.id)}
                              style={{ cursor: 'pointer', accentColor: '#0284c7', width: 15, height: 15 }}
                            />
                            <span style={{ fontWeight: 700, color: isSelected ? '#f8fafc' : '#64748b', fontSize: 12 }}>
                              {feature.id || `F${idx + 1}`}
                            </span>
                          </label>
                          <span style={{ fontSize: 9, padding: '2px 6px', borderRadius: 3, background: badgeBg, color: badgeColor, fontWeight: 600 }}>
                            {feature.type}
                          </span>
                        </div>

                        <div style={{ fontWeight: 600, color: isSelected ? '#38bdf8' : '#94a3b8', fontSize: 12, paddingLeft: 23 }}>
                          {feature.name}
                        </div>

                        <div style={{ color: '#64748b', fontSize: 10, display: 'flex', gap: 6, paddingLeft: 23 }}>
                          <span>角色: {feature.role}</span>
                          <span>•</span>
                          <span>公差: {feature.tolerance_key}</span>
                        </div>
                      </div>
                    );
                  }))}
                </div>
              </div>
            );
          })() : (
            <>
              <div style={{ height: 40, borderBottom: '1px solid #262626', background: '#171717', display: 'flex', alignItems: 'center', padding: '0 16px', justifyContent: 'space-between' }}>
                <span style={{ fontSize: 13, fontWeight: 500 }}>3D 互動檢視</span>
                <span style={{ fontSize: 11, color: '#555' }}>選中的零件</span>
              </div>
              <div style={{ flex: 1, position: 'relative', cursor: 'move' }}>
                {currentStlUrl ? (
                  <Canvas
                    key={currentStlUrl}
                    camera={{ position: [50, 50, 50], fov: 50, near: 0.01, far: 100000 }}
                    gl={{ antialias: true, powerPreference: 'high-performance' }}
                    onCreated={({ gl }) => {
                      gl.setPixelRatio(Math.min(window.devicePixelRatio, 2));
                    }}
                  >
                    <color attach="background" args={["#111111"]} />
                    <ambientLight intensity={0.8} />
                    <directionalLight position={[100, 100, 100]} intensity={1.5} />
                    <directionalLight position={[-100, -50, -100]} intensity={0.5} />
                    <pointLight position={[0, 100, 0]} intensity={0.5} />
                    <SinglePartViewer stlUrl={currentStlUrl} />
                    <OrbitControls makeDefault enableDamping dampingFactor={0.1} />
                    <gridHelper args={[200, 20, '#333333', '#222222']} />
                  </Canvas>
                ) : (
                  <div style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', color: '#555', flexDirection: 'column' }}>
                    <AlertTriangle size={32} style={{ marginBottom: 12, opacity: 0.3 }} />
                    <span style={{ fontSize: 13 }}>選擇零件以載入 3D 模型</span>
                  </div>
                )}
              </div>
            </>
          )}
        </div>
        </>
        )}

      </div>


      {evidenceViewer && (
        <div
          onClick={() => setEvidenceViewer(null)}
          style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.82)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1200, padding: 20 }}
        >
          <div
            onClick={(event) => event.stopPropagation()}
            style={{ width: 'min(1180px, 96vw)', height: 'min(820px, 92vh)', background: '#171717', border: '1px solid #404040', borderRadius: 6, display: 'flex', flexDirection: 'column', overflow: 'hidden', boxShadow: '0 20px 50px rgba(0,0,0,0.8)' }}
          >
            <div style={{ height: 48, flexShrink: 0, background: '#262626', borderBottom: '1px solid #404040', padding: '0 12px', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
              <div style={{ minWidth: 0 }}>
                <div style={{ color: '#f5f5f5', fontSize: 12, fontWeight: 700, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  參考案例：{evidenceViewer.caseId}
                </div>
                <div style={{ color: '#a3a3a3', fontSize: 10 }}>{evidenceViewer.modelName}</div>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <button
                  type="button"
                  onClick={() => setEvidenceViewer(current => current ? { ...current, mode: 'pdf' } : current)}
                  style={{ background: evidenceViewer.mode === 'pdf' ? '#2563eb' : '#171717', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', padding: '5px 9px', fontSize: 10, cursor: 'pointer' }}
                >
                  PDF
                </button>
                <button
                  type="button"
                  onClick={() => setEvidenceViewer(current => current ? { ...current, mode: 'svg' } : current)}
                  style={{ background: evidenceViewer.mode === 'svg' ? '#2563eb' : '#171717', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', padding: '5px 9px', fontSize: 10, cursor: 'pointer' }}
                >
                  向量圖
                </button>
                <button
                  type="button"
                  onClick={() => window.open(evidenceViewer.mode === 'pdf' ? evidenceViewer.pdfUrl : evidenceViewer.svgUrl, '_blank', 'noopener,noreferrer')}
                  title="在新分頁開啟"
                  style={{ background: '#171717', border: '1px solid #404040', borderRadius: 3, color: '#cbd5e1', width: 28, height: 27, display: 'grid', placeItems: 'center', cursor: 'pointer' }}
                >
                  <ExternalLink size={13} />
                </button>
                <button
                  type="button"
                  onClick={() => setEvidenceViewer(null)}
                  title="關閉"
                  style={{ background: '#171717', border: '1px solid #404040', borderRadius: 3, color: '#cbd5e1', width: 28, height: 27, display: 'grid', placeItems: 'center', cursor: 'pointer' }}
                >
                  <X size={14} />
                </button>
              </div>
            </div>
            <div style={{ flex: 1, minHeight: 0, background: '#0f0f0f' }}>
              {evidenceViewer.mode === 'pdf' ? (
                <iframe title={`PDF ${evidenceViewer.caseId}`} src={evidenceViewer.pdfUrl} style={{ width: '100%', height: '100%', border: 0, background: '#fff' }} />
              ) : (
                <img src={evidenceViewer.svgUrl} alt={`圖面 ${evidenceViewer.modelName}`} style={{ width: '100%', height: '100%', objectFit: 'contain', background: '#fff' }} />
              )}
            </div>
          </div>
        </div>
      )}

      {/* 儲存自訂樣板 Modal (Save Template Preset Modal) */}
      {saveTemplateModalOpen && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.75)', backdropFilter: 'blur(4px)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000 }}>
          <div style={{ width: 440, background: '#0f172a', border: '1px solid #334155', borderRadius: 12, padding: 24, boxShadow: '0 20px 50px rgba(0,0,0,0.8)' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 16 }}>
              <Save size={20} color="#38bdf8" />
              <h3 style={{ margin: 0, fontSize: 16, color: '#f8fafc', fontWeight: 700 }}>儲存標註偏好為新樣板</h3>
            </div>

            <p style={{ fontSize: 12, color: '#94a3b8', marginBottom: 16, lineHeight: 1.5 }}>
              系統將會記住目前已勾選的 <strong>{selectedFeatureIds.size}</strong> 處特徵類型、自訂公差與視圖偏好。下次載入任何相似的新模型時，點選「一鍵套用」即可自動批次標註！
            </p>

            <div style={{ marginBottom: 14 }}>
              <label style={{ display: 'block', fontSize: 12, color: '#cbd5e1', marginBottom: 6, fontWeight: 600 }}>
                樣板名稱 (Template Name)
              </label>
              <input
                type="text"
                value={newTemplateName}
                onChange={(e) => setNewTemplateName(e.target.value)}
                placeholder="例如：精密風扇軸標準風格、葉輪轉子精密級..."
                style={{ width: '100%', boxSizing: 'border-box', padding: '8px 12px', background: '#0b1120', border: '1px solid #3b82f6', borderRadius: 6, color: '#f8fafc', fontSize: 13 }}
                autoFocus
              />
            </div>

            <div style={{ marginBottom: 20 }}>
              <label style={{ display: 'block', fontSize: 12, color: '#cbd5e1', marginBottom: 6, fontWeight: 600 }}>
                樣板說明 (Description)
              </label>
              <textarea
                value={newTemplateDesc}
                onChange={(e) => setNewTemplateDesc(e.target.value)}
                placeholder="簡短描述此樣板的適用範圍或特殊公差需求..."
                rows={3}
                style={{ width: '100%', boxSizing: 'border-box', padding: '8px 12px', background: '#0b1120', border: '1px solid #334155', borderRadius: 6, color: '#f8fafc', fontSize: 12, resize: 'none' }}
              />
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10 }}>
              <button
                onClick={() => setSaveTemplateModalOpen(false)}
                style={{ padding: '8px 16px', background: '#1e293b', border: '1px solid #475569', borderRadius: 6, color: '#cbd5e1', fontSize: 13, cursor: 'pointer', fontWeight: 600 }}
              >
                取消
              </button>
              <button
                onClick={handleSaveNewTemplate}
                disabled={!newTemplateName.trim()}
                style={{ padding: '8px 18px', background: newTemplateName.trim() ? '#2563eb' : '#334155', border: 'none', borderRadius: 6, color: '#fff', fontSize: 13, cursor: newTemplateName.trim() ? 'pointer' : 'not-allowed', fontWeight: 700 }}
              >
                確認儲存樣板
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
  };

  return <>
    {renderWorkspace()}
    {user.role === 'ADMIN' && !results?.diff_result && (
      <button type="button" onClick={() => { setLibraryArtifactId(undefined); setCaseLibraryOpen(true); }} style={{ position: 'fixed', left: 18, bottom: 18, zIndex: 1050, display: 'flex', gap: 7, alignItems: 'center', background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#ddd', padding: '9px 12px', fontSize: 12 }}><Database size={15} />舊版推薦案例庫 [Archive]</button>
    )}
    {user.role === 'ADMIN' && !results?.diff_result && caseLibraryOpen && <CaseLibraryPanel initialArtifactId={libraryArtifactId} isAdmin onClose={() => setCaseLibraryOpen(false)} onChanged={refreshCaseCollections} />}
    {kbUploadOpen && <KbUploadModal isAdmin={user.role === 'ADMIN'} onClose={() => setKbUploadOpen(false)} />}
    {v3QueueJob && !(annotationJobId || annotationTask) && (() => {
      const isTerm = v3QueueJob.status === 'completed' || v3QueueJob.status === 'error';
      const isQueued = v3QueueJob.status === 'queued' && (v3QueueJob.queue_position || 0) > 0;
      const pct = Math.max(8, Math.min(100, Math.round((v3QueueJob.progress || (isQueued ? 0.1 : 0.5)) * 100)));
      const op = v3QueueJob.operation || 'v3_render';
      const cardTitle =
        op === 'v3_analyse'
          ? 'V5.8 3D 幾何分析佇列'
          : op === 'v3_apply_company_drawing'
            ? 'V5.8 歷史圖庫比對佇列'
            : 'V5.8 智慧出圖佇列';
      const stepLabels =
        op === 'v3_analyse'
          ? ['等待資源', '3D 幾何分析', '分析完成']
          : op === 'v3_apply_company_drawing'
            ? ['等待資源', '圖庫規則比對', '套用完成']
            : ['等待資源', '繪製標註', '保存歷史'];
      return (
        <div
          role="status"
          className="annotation-task"
          style={v3QueueJob.status === 'error' ? { borderColor: '#991b1b' } : undefined}
        >
          <div className="annotation-task-heading">
            {v3QueueJob.status === 'error' ? <AlertTriangle size={17} color="#f87171" /> : v3QueueJob.status === 'completed' ? <CheckCircle size={17} color="#22c55e" /> : <Loader2 size={17} className="animate-spin" color="#60a5fa" />}
            <strong style={{ fontSize: 13 }}>{cardTitle}</strong>
            <span className="annotation-task-badge">
              {v3QueueJob.status === 'completed' ? (v3QueueJob.cache_hit ? '快取秒載' : '已完成') : v3QueueJob.status === 'error' ? '失敗' : isQueued ? '排隊中' : '執行中'}
            </span>
            {isTerm && (
              <button type="button" aria-label="關閉出圖通知" onClick={() => setV3QueueJob(null)} className="annotation-task-close">
                <X size={15} />
              </button>
            )}
          </div>
          <div
            className="annotation-task-message"
            style={v3QueueJob.status === 'error' ? { color: '#fecaca' } : undefined}
          >
            {v3QueueJob.status === 'error' ? (v3QueueJob.error || v3QueueJob.message) : (v3QueueJob.message || '正在處理任務')}
          </div>
          {v3QueueJob.status !== 'error' && (
            <>
              <div className="annotation-task-meta">
                <span>
                  {isQueued
                    ? `等待順位：第 ${v3QueueJob.queue_position} 位（佇列共 ${v3QueueJob.queue_length} 筆）`
                    : v3QueueJob.status === 'completed'
                      ? (v3QueueJob.cache_hit ? '已載入伺服器快取' : '階段已完成')
                      : `Worker 上限 ${v3QueueJob.worker_limit || 1}`}
                </span>
                <span>{isQueued ? '等待算力' : `${pct}%`}</span>
              </div>
              <div className="annotation-task-track" role="progressbar" aria-label="V5.5 任務進度" aria-valuemin={0} aria-valuemax={100} aria-valuenow={isQueued ? undefined : pct}>
                <div className={`annotation-task-fill${isQueued ? ' is-waiting' : ''}`} style={isQueued ? undefined : { width: `${pct}%` }} />
              </div>
              <div className="annotation-task-steps">
                <span className={!isQueued ? 'is-done' : ''}>{stepLabels[0]}</span>
                <span className={v3QueueJob.status === 'processing' || v3QueueJob.status === 'completed' ? 'is-done' : ''}>{stepLabels[1]}</span>
                <span className={v3QueueJob.status === 'completed' ? 'is-done' : ''}>{stepLabels[2]}</span>
              </div>
            </>
          )}
        </div>
      );
    })()}
    {(annotationJobId || annotationTask) && (
      <div role="status" className="annotation-task">
        <div className="annotation-task-heading">
          {annotationTask?.status === 'error' ? <AlertTriangle size={17} /> : terminalAnnotation ? <CheckCircle size={17} /> : <Loader2 size={17} className="animate-spin" color="#60a5fa" />}
          <strong style={{ fontSize: 13 }}>智慧標註工作</strong>
          <span className="annotation-task-badge">{annotationTask?.status === 'completed' ? '已完成' : annotationTask?.status === 'error' ? '失敗' : annotationQueuePosition > 0 ? '排隊中' : '執行中'}</span>
          {terminalAnnotation && <button type="button" aria-label="關閉工作通知" onClick={() => {
            setAnnotationJobId(null); setAnnotationTask(null);
            window.localStorage.removeItem(`cad-annotation-job:${user.id}`);
          }} className="annotation-task-close"><X size={15} /></button>}
        </div>
        <div className="annotation-task-message">{annotationTask?.status === 'error' ? annotationTask.error || annotationTask.message : annotationTask?.message || annotationJobMessage || '正在處理'}</div>
        {annotationTask?.status !== 'error' && <>
          <div className="annotation-task-meta">
            <span>{annotationQueuePosition > 0 ? `等待順位：第 ${annotationQueuePosition} 位` : terminalAnnotation ? '工程圖已保存' : `Worker 上限 ${annotationWorkerLimit}`}</span>
            <span>{annotationQueuePosition > 0 ? '等待資源' : `${Math.round(taskFraction * 100)}% · 階段進度`}</span>
          </div>
          <div className="annotation-task-track" role="progressbar" aria-label="智慧標註進度" aria-valuemin={0} aria-valuemax={100} aria-valuenow={annotationQueuePosition > 0 ? undefined : Math.round(taskFraction * 100)}>
            <div className={`annotation-task-fill${annotationQueuePosition > 0 ? ' is-waiting' : ''}`} style={annotationQueuePosition > 0 ? undefined : { width: `${taskFraction * 100}%` }} />
          </div>
          <div className="annotation-task-steps">{['等待資源', '繪製標註', '儲存成果'].map((label, index) => <span key={label} className={taskFraction >= index / 3 && annotationQueuePosition === 0 ? 'is-done' : ''}>{label}</span>)}</div>
        </>}
        {annotationTask?.status === 'completed' && annotationTask.result && <button type="button" onClick={openAnnotationResult} disabled={isOpeningAnnotationResult || !workspaceRestored} className="annotation-task-action">
          {isOpeningAnnotationResult ? '載入成果中…' : '查看工程圖成果'}
        </button>}
      </div>
    )}
  </>;
}


function App() {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [checkingSession, setCheckingSession] = useState(true);
  const [accountOpen, setAccountOpen] = useState(false);
  const [v4LabInfo, setV4LabInfo] = useState<V4LabInfoResponse | null>(null);
  const [outdatedFrontendBuild, setOutdatedFrontendBuild] = useState<string | null>(null);
  const [connectionBanner, setConnectionBanner] = useState<{
    connected: boolean;
    maintenance: boolean;
    showReconnected: boolean;
  }>({
    connected: true,
    maintenance: false,
    showReconnected: false,
  });
  const workspaceStatusRef = useRef<string>('restoring');
  const autoReloadedRef = useRef<boolean>(false);

  useEffect(() => {
    let reconnectHideTimer: number | null = null;
    const onConnectionState = (event: Event) => {
      const detail = (event as CustomEvent<DrawbridgeConnectionState>).detail;
      if (!detail) return;
      if (reconnectHideTimer !== null) {
        window.clearTimeout(reconnectHideTimer);
        reconnectHideTimer = null;
      }
      setConnectionBanner({
        connected: Boolean(detail.connected),
        maintenance: Boolean(detail.maintenance),
        showReconnected: Boolean(detail.connected && detail.reconnected),
      });
      if (detail.connected && detail.reconnected) {
        reconnectHideTimer = window.setTimeout(() => {
          reconnectHideTimer = null;
          setConnectionBanner((prev) => (prev.showReconnected ? { ...prev, showReconnected: false } : prev));
        }, 4500);
      }
    };
    window.addEventListener(DRAWBRIDGE_CONNECTION_EVENT, onConnectionState);
    return () => {
      if (reconnectHideTimer !== null) window.clearTimeout(reconnectHideTimer);
      window.removeEventListener(DRAWBRIDGE_CONNECTION_EVENT, onConnectionState);
    };
  }, []);

  const handleWorkspaceStatusChange = useCallback((nextStatus: string) => {
    workspaceStatusRef.current = nextStatus;
  }, []);

  const handleFrontendBuildOutdated = useCallback((newBuildId: string) => {
    if (workspaceStatusRef.current === 'idle') {
      if (!autoReloadedRef.current) {
        autoReloadedRef.current = true;
        window.location.reload();
      }
      return;
    }
    setOutdatedFrontendBuild(newBuildId);
  }, []);

  useEffect(() => {
    axios.get(`${API_BASE}/api/auth/me`, { withCredentials: true })
      .then(response => {
        setUser(response.data.user);
        if (response.data.user?.must_change_password && response.data.user?.role !== 'ADMIN') setAccountOpen(true);
      })
      .catch(() => setUser(null))
      .finally(() => setCheckingSession(false));
  }, []);

  useEffect(() => {
    if (!user) {
      setV4LabInfo(null);
      return;
    }
    let active = true;
    fetchV4LabInfo()
      .then(info => {
        if (active) setV4LabInfo(info);
      })
      .catch(() => {
        if (active) setV4LabInfo(null);
      });
    return () => {
      active = false;
    };
  }, [user]);

  useEffect(() => {
    if (user?.must_change_password && user.role !== 'ADMIN') setAccountOpen(true);
  }, [user?.must_change_password, user?.role]);

  const logout = async () => {
    try {
      await axios.post(`${API_BASE}/api/auth/logout`, {}, { withCredentials: true });
    } finally {
      setAccountOpen(false);
      window.sessionStorage.removeItem('cad-authenticated-session');
      setUser(null);
    }
  };

  if (checkingSession) {
    return <div style={{ minHeight: '100vh', background: '#0a0a0a', color: '#aaa', display: 'grid', placeItems: 'center' }}>正在確認登入狀態</div>;
  }
  if (!user) {
    return <LoginPage onLogin={setUser} />;
  }
  return (
    <div style={{ height: '100vh', minHeight: 0, display: 'flex', flexDirection: 'column', background: '#0a0a0a' }}>
      <div className="system-sessionbar">
        <div style={{ display: 'flex', alignItems: 'center', gap: 9, fontSize: 12 }}>
          <ShieldCheck size={15} color="#60a5fa" />
          <span className="system-session-label" style={{ color: '#737373' }}>工程師工作階段</span>
          <span style={{ border: '1px solid #3a3a3a', background: '#1f1f1f', padding: '2px 6px', color: user.role === 'ADMIN' ? '#93c5fd' : '#cbd5e1' }}>{user.role}</span>
          {Boolean(v4LabInfo?.sandbox_isolated) && (v4LabInfo?.engine_edition === 'V4_LAB' || v4LabInfo?.engine_edition === 'V5_LAB') && (
            <span
              title={`${v4LabInfo.v5_engine_active ? 'V5.0 通用工程圖引擎實驗沙盒' : 'V4 實驗沙盒'} · 隔離=${v4LabInfo.sandbox_isolated ? '是' : '否'} · DB=${v4LabInfo.db_name} · 圖庫=${v4LabInfo.db_drawings_count} · BOM=${v4LabInfo.bom_non_blind_count}`}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 5,
                padding: '2px 8px',
                borderRadius: 4,
                background: '#2563eb',
                border: '1px solid #2563eb',
                color: '#ffffff',
                fontSize: 11,
                fontWeight: 700,
                letterSpacing: '0.03em',
                whiteSpace: 'nowrap',
              }}
            >
              <FlaskConical size={12} />
              <span>{v4LabInfo.v5_engine_active ? 'V5 LAB' : 'V4 LAB'}</span>
              {v4LabInfo.sandbox_isolated && (
                <span
                  style={{
                    background: '#262626',
                    color: '#bfdbfe',
                    padding: '0 4px',
                    borderRadius: 2,
                    fontSize: 10,
                    fontWeight: 600,
                  }}
                >
                  SANDBOX
                </span>
              )}
            </span>
          )}
          {user.role === 'ADMIN' && Boolean(v4LabInfo?.sandbox_isolated) && (v4LabInfo?.engine_edition === 'V4_LAB' || v4LabInfo?.engine_edition === 'V5_LAB') && (
            <a
              href="/convergence"
              target="_blank"
              rel="noreferrer"
              title="開啟 V5.1 自主閉環即時收斂監控看板"
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 5,
                padding: '2px 8px',
                borderRadius: 4,
                background: '#262626',
                border: '1px solid #3f3f46',
                color: '#e5e7eb',
                fontSize: 11,
                fontWeight: 600,
                textDecoration: 'none',
                whiteSpace: 'nowrap',
              }}
            >
              <Activity size={12} color="#60a5fa" />
              <span>收斂監控</span>
            </a>
          )}
        </div>
        <SystemStatus onFrontendBuildOutdated={handleFrontendBuildOutdated} />
        <button
          type="button"
          onClick={() => setAccountOpen(true)}
          title="工程師帳號與偏好"
          style={{ height: 32, display: 'flex', alignItems: 'center', gap: 7, padding: '0 12px', background: '#262626', border: '1px solid #3a3a3a', borderRadius: 4, color: '#fff', cursor: 'pointer' }}
        >
          <UserRound size={15} /> {user.display_name}
        </button>
      </div>
      {!connectionBanner.connected && (
        <div
          role="alert"
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 9,
            padding: '7px 16px',
            background: '#2a1d0b',
            borderBottom: '1px solid #92400e',
            color: '#fde68a',
            fontSize: 12,
            fontWeight: 500,
            flexShrink: 0,
          }}
        >
          <WifiOff size={14} color="#fbbf24" style={{ flexShrink: 0 }} />
          <span>與伺服器連線中斷，正在自動重新連線…（已完成作業與模型資料均安全保留）</span>
        </div>
      )}
      {connectionBanner.connected && connectionBanner.showReconnected && (
        <div
          role="status"
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 10,
            padding: '7px 16px',
            background: '#0f291e',
            borderBottom: '1px solid #166534',
            color: '#86efac',
            fontSize: 12,
            fontWeight: 500,
            flexShrink: 0,
          }}
        >
          <Wifi size={14} color="#4ade80" style={{ flexShrink: 0 }} />
          <span>已重新連線至伺服器</span>
          <button
            type="button"
            aria-label="關閉連線通知"
            onClick={() => setConnectionBanner((prev) => ({ ...prev, showReconnected: false }))}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              padding: 2,
              background: 'transparent',
              border: '1px solid #166534',
              borderRadius: 3,
              color: '#86efac',
              cursor: 'pointer',
            }}
          >
            <X size={12} />
          </button>
        </div>
      )}
      {connectionBanner.connected && connectionBanner.maintenance && (
        <div
          role="alert"
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 9,
            padding: '7px 16px',
            background: '#2a1d0b',
            borderBottom: '1px solid #92400e',
            color: '#fde68a',
            fontSize: 12,
            fontWeight: 500,
            flexShrink: 0,
          }}
        >
          <AlertTriangle size={14} color="#fbbf24" style={{ flexShrink: 0 }} />
          <span>系統目前處於維護模式，暫停派送新作業，請稍候再試。</span>
        </div>
      )}
      {outdatedFrontendBuild && (
        <div
          role="alert"
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 12,
            padding: '7px 16px',
            background: '#1e3a8a',
            borderBottom: '1px solid #2563eb',
            color: '#eff6ff',
            fontSize: 12,
            fontWeight: 500,
            flexShrink: 0,
          }}
        >
          <RefreshCw size={14} color="#93c5fd" />
          <span>系統前端已更新，請點此重新載入以套用最新繪圖引擎與介面</span>
          <button
            type="button"
            onClick={() => window.location.reload()}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 5,
              padding: '3px 10px',
              borderRadius: 4,
              border: '1px solid #3b82f6',
              background: '#2563eb',
              color: '#ffffff',
              fontSize: 12,
              fontWeight: 600,
              cursor: 'pointer',
              whiteSpace: 'nowrap',
            }}
          >
            <RefreshCw size={12} />
            <span>立即更新</span>
          </button>
        </div>
      )}
      <div style={{ flex: 1, minHeight: 0 }}>
        <WorkspaceApp key={user.id} user={user} onWorkspaceStatusChange={handleWorkspaceStatusChange} />
      </div>
      {accountOpen && (
        <AccountDialog
          user={user}
          onClose={() => setAccountOpen(false)}
          onLogout={logout}
        />
      )}
    </div>
  );
}

export default App;
