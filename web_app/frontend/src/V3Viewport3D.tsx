import { useEffect, useMemo, useRef, useState } from 'react';
import { Canvas, type ThreeEvent, useThree } from '@react-three/fiber';
import { Line, OrbitControls } from '@react-three/drei';
import * as THREE from 'three';
import { Ban, Crosshair, Filter, Flame, Layers, Maximize2, MousePointerClick, Paintbrush, Ruler } from 'lucide-react';
import type {
  V3DimensionIntent,
  V3FaceIndexedMesh,
  V3FaceRange,
  V3HeatpipeThermalZones,
  V3SurfaceZoneItem,
} from './v3AagApi';

interface Props {
  mesh: V3FaceIndexedMesh | null;
  intents: V3DimensionIntent[];
  selectedIntentIds: Set<string>;
  hoveredIntentId: string | null;
  focusedIntentId?: string | null;
  focusedRelatedIds?: Set<string>;
  categoryFilter: string;
  interactionMode: 'feature' | 'face_pick';
  pickedFaceIds: string[];
  livePickedPreview: V3DimensionIntent[];
  externalHighlightFaceIds?: Set<string>;
  surfaceZones?: V3SurfaceZoneItem[];
  hoveredZoneId?: string | null;
  heatpipeThermalZones?: V3HeatpipeThermalZones | null;
  isLoadingMesh?: boolean;
  onChangeMode: (mode: 'feature' | 'face_pick') => void;
  onChangeCategory: (cat: string) => void;
  onHoverIntent: (id: string | null) => void;
  onToggleIntent: (id: string) => void;
  onFocusIntents?: (intentIds: string[], sourceFaceId?: string) => void;
  onTogglePickFace: (faceId: string) => void;
  onShiftClickFace?: (faceId: string) => void;
  onAddPreviewIntent: (intent: V3DimensionIntent) => void;
  onConfirmMeasureFaces: () => void;
  onClearPickedFaces: () => void;
  onAssignPickedFacesToZone?: (zoneType: 'PAINT_COATING' | 'HEAT_SOURCE_CONTACT' | 'KEEP_OUT_MASK') => void;
}

const CATEGORIES: ReadonlyArray<[string, string]> = [
  ['all', '核心顯示'],
  ['shaft', '軸段'],
  ['annular', '環壁'],
  ['hole', '孔群'],
  ['thickness', '厚度'],
  ['chamfer', '倒角/圓角'],
  ['angle', '角度'],
  ['datum_ring', '基準/同軸'],
];

function hexToRgb01(hex?: string): [number, number, number] {
  const clean = (hex || '').replace('#', '').trim();
  if (clean.length === 6) {
    const n = parseInt(clean, 16);
    if (!Number.isNaN(n)) {
      return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
    }
  }
  return [0.13, 0.77, 0.37];
}

function CameraController({
  radius,
  preset,
  presetTick,
}: {
  radius: number;
  preset: 'iso' | 'front' | 'top' | 'right';
  presetTick: number;
}) {
  const { camera } = useThree();
  const controlsRef = useRef<any>(null);

  useEffect(() => {
    const dist = Math.max(radius * 2.6, 12);
    if (preset === 'front') {
      camera.up.set(0, 0, 1);
      camera.position.set(0, -dist, 0);
    } else if (preset === 'top') {
      camera.up.set(0, 1, 0);
      camera.position.set(0, 0, dist);
    } else if (preset === 'right') {
      camera.up.set(0, 0, 1);
      camera.position.set(dist, 0, 0);
    } else {
      camera.up.set(0, 0, 1);
      camera.position.set(dist * 0.72, -dist * 0.72, dist * 0.62);
    }
    camera.lookAt(0, 0, 0);
    camera.updateProjectionMatrix();
    if (controlsRef.current) {
      controlsRef.current.target.set(0, 0, 0);
      controlsRef.current.update();
    }
  }, [camera, radius, preset, presetTick]);

  return <OrbitControls ref={controlsRef} makeDefault enableDamping dampingFactor={0.08} />;
}

function SolidFaceMesh({
  mesh,
  highlightedFaceIds,
  focusedFaceIds,
  pickedFaceIds,
  externalHighlightFaceIds,
  hoveredFaceId,
  zoneFaceColorMap,
  hoveredZoneFaceIds,
  showSurfaceZoneColors,
  onHoverFace,
  onClickFace,
}: {
  mesh: V3FaceIndexedMesh;
  highlightedFaceIds: Set<string>;
  focusedFaceIds?: Set<string>;
  pickedFaceIds: Set<string>;
  externalHighlightFaceIds?: Set<string>;
  hoveredFaceId: string | null;
  zoneFaceColorMap: Map<string, [number, number, number]>;
  hoveredZoneFaceIds: Set<string>;
  showSurfaceZoneColors: boolean;
  onHoverFace: (fid: string | null) => void;
  onClickFace: (fid: string, shiftKey: boolean) => void;
}) {
  const center = useMemo(() => new THREE.Vector3(...mesh.center), [mesh.center]);

  const geometry = useMemo(() => {
    const g = new THREE.BufferGeometry();
    const pos = new Float32Array(mesh.positions.length);
    for (let i = 0; i < mesh.positions.length; i += 3) {
      pos[i] = mesh.positions[i] - center.x;
      pos[i + 1] = mesh.positions[i + 1] - center.y;
      pos[i + 2] = mesh.positions[i + 2] - center.z;
    }
    g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
    g.setAttribute('normal', new THREE.BufferAttribute(new Float32Array(mesh.normals), 3));
    const colors = new Float32Array(mesh.positions.length);
    g.setAttribute('color', new THREE.BufferAttribute(colors, 3));
    return g;
  }, [mesh, center]);

  useEffect(() => {
    return () => {
      geometry.dispose();
    };
  }, [geometry]);

  const triToFace = useMemo(() => {
    const arr = new Array<string>(mesh.triangle_count);
    for (const r of mesh.face_ranges) {
      for (let t = r.start_tri; t < r.start_tri + r.tri_count; t++) {
        arr[t] = r.face_id;
      }
    }
    return arr;
  }, [mesh]);

  useEffect(() => {
    const colorAttr = geometry.getAttribute('color') as THREE.BufferAttribute;
    const arr = colorAttr.array as Float32Array;
    for (const r of mesh.face_ranges) {
      let cr = 0.56;
      let cg = 0.60;
      let cb = 0.66;
      if (pickedFaceIds.has(r.face_id)) {
        cr = 0.06; cg = 0.73; cb = 0.85;
      } else if (hoveredFaceId === r.face_id || hoveredZoneFaceIds.has(r.face_id)) {
        cr = 0.98; cg = 0.75; cb = 0.14;
      } else if (focusedFaceIds?.has(r.face_id) || externalHighlightFaceIds?.has(r.face_id)) {
        cr = 0.96; cg = 0.62; cb = 0.04;
      } else if (showSurfaceZoneColors && zoneFaceColorMap.has(r.face_id)) {
        const zc = zoneFaceColorMap.get(r.face_id)!;
        cr = zc[0]; cg = zc[1]; cb = zc[2];
      } else if (highlightedFaceIds.has(r.face_id)) {
        cr = 0.23; cg = 0.51; cb = 0.96;
      }
      for (let t = r.start_tri; t < r.start_tri + r.tri_count; t++) {
        const base = t * 9;
        for (let v = 0; v < 3; v++) {
          arr[base + v * 3] = cr;
          arr[base + v * 3 + 1] = cg;
          arr[base + v * 3 + 2] = cb;
        }
      }
    }
    colorAttr.needsUpdate = true;
  }, [geometry, mesh.face_ranges, highlightedFaceIds, focusedFaceIds, pickedFaceIds, externalHighlightFaceIds, hoveredFaceId, zoneFaceColorMap, hoveredZoneFaceIds, showSurfaceZoneColors]);

  const handleMove = (e: ThreeEvent<PointerEvent>) => {
    e.stopPropagation();
    if (typeof e.faceIndex === 'number' && triToFace[e.faceIndex]) {
      onHoverFace(triToFace[e.faceIndex]);
    }
  };

  const handleClick = (e: ThreeEvent<MouseEvent>) => {
    e.stopPropagation();
    if (typeof e.faceIndex === 'number' && triToFace[e.faceIndex]) {
      onClickFace(triToFace[e.faceIndex], Boolean(e.shiftKey || e.nativeEvent?.shiftKey));
    }
  };

  return (
    <mesh
      geometry={geometry}
      onPointerMove={handleMove}
      onPointerOut={() => onHoverFace(null)}
      onClick={handleClick}
    >
      <meshStandardMaterial
        vertexColors
        metalness={0.22}
        roughness={0.45}
        side={THREE.DoubleSide}
        polygonOffset
        polygonOffsetFactor={1}
        polygonOffsetUnits={1}
      />
    </mesh>
  );
}

function FeatureOverlays({
  mesh,
  intents,
  selectedIntentIds,
  hoveredIntentId,
  focusedIntentId,
  focusedRelatedIds,
  categoryFilter,
  onHoverIntent,
  onToggleIntent,
  onFocusIntents,
}: {
  mesh: V3FaceIndexedMesh;
  intents: V3DimensionIntent[];
  selectedIntentIds: Set<string>;
  hoveredIntentId: string | null;
  focusedIntentId?: string | null;
  focusedRelatedIds?: Set<string>;
  categoryFilter: string;
  onHoverIntent: (id: string | null) => void;
  onToggleIntent: (id: string) => void;
  onFocusIntents?: (intentIds: string[], sourceFaceId?: string) => void;
}) {
  const center = useMemo(() => new THREE.Vector3(...mesh.center), [mesh.center]);
  const radiusScale = Math.max(mesh.diagonal * 0.008, 0.12);

  const visibleIntents = useMemo(() => {
    return intents.filter((it) => {
      if (
        it.intent_id === hoveredIntentId ||
        it.intent_id === focusedIntentId ||
        focusedRelatedIds?.has(it.intent_id)
      ) {
        return true;
      }
      if (categoryFilter === 'all') return selectedIntentIds.has(it.intent_id);
      if (categoryFilter === 'chamfer') return it.category === 'chamfer' || it.category === 'fillet';
      if (categoryFilter === 'datum_ring') {
        return (
          it.intent_id.startsWith('ref_pp::') ||
          it.intent_id.startsWith('ref_ring::') ||
          it.feature_family === 'DATUM_STEP' ||
          it.feature_family === 'COAXIAL_RING'
        );
      }
      return it.category === categoryFilter;
    });
  }, [intents, hoveredIntentId, focusedIntentId, focusedRelatedIds, selectedIntentIds, categoryFilter]);

  const handleOverlayClick = (intentId: string) => {
    if (onFocusIntents) {
      onFocusIntents([intentId]);
    } else {
      onToggleIntent(intentId);
    }
  };

  return (
    <group>
      {visibleIntents.map((it) => {
        const dg = (it.display_geometry || {}) as Record<string, any>;
        const isFocused = it.intent_id === focusedIntentId;
        const isRelated = !isFocused && Boolean(focusedRelatedIds?.has(it.intent_id));
        const isHov = it.intent_id === hoveredIntentId;
        const isSel = selectedIntentIds.has(it.intent_id);
        const color = isFocused
          ? '#f59e0b'
          : isHov
            ? '#fbbf24'
            : isRelated
              ? '#d97706'
              : isSel
                ? '#2563eb'
                : '#10b981';
        const isEmphasized = isFocused || isHov;

        const pStart = Array.isArray(dg.start) ? dg.start : Array.isArray(dg.p1) ? dg.p1 : null;
        const pEnd = Array.isArray(dg.end) ? dg.end : Array.isArray(dg.p2) ? dg.p2 : null;
        if (dg.kind === 'linear_span' && pStart && pEnd) {
          const s = new THREE.Vector3(pStart[0], pStart[1], pStart[2]).sub(center);
          const e = new THREE.Vector3(pEnd[0], pEnd[1], pEnd[2]).sub(center);
          const dir = e.clone().sub(s);
          const len = dir.length();
          if (len < 1e-4) return null;
          const mid = s.clone().add(e).multiplyScalar(0.5);
          const q = new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir.clone().normalize());
          const r = radiusScale * (isEmphasized ? 1.55 : isRelated ? 1.2 : 0.9);
          return (
            <mesh
              key={it.intent_id}
              position={mid}
              quaternion={q}
              onPointerOver={(ev) => { ev.stopPropagation(); onHoverIntent(it.intent_id); }}
              onPointerOut={() => onHoverIntent(null)}
              onClick={(ev) => { ev.stopPropagation(); handleOverlayClick(it.intent_id); }}
            >
              <cylinderGeometry args={[r, r, len, 12]} />
              <meshBasicMaterial color={color} transparent opacity={isEmphasized ? 0.96 : 0.74} depthTest={false} />
            </mesh>
          );
        }

        if (dg.kind === 'ring_circle' && Array.isArray(dg.center) && Array.isArray(dg.axis) && typeof dg.radius === 'number') {
          const cPos = new THREE.Vector3(dg.center[0], dg.center[1], dg.center[2]).sub(center);
          const axVec = new THREE.Vector3(dg.axis[0], dg.axis[1], dg.axis[2]).normalize();
          const q = new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 0, 1), axVec);
          const tubeR = radiusScale * (isEmphasized ? 1.45 : isRelated ? 1.15 : 0.85);
          return (
            <mesh
              key={it.intent_id}
              position={cPos}
              quaternion={q}
              onPointerOver={(ev) => { ev.stopPropagation(); onHoverIntent(it.intent_id); }}
              onPointerOut={() => onHoverIntent(null)}
              onClick={(ev) => { ev.stopPropagation(); handleOverlayClick(it.intent_id); }}
            >
              <torusGeometry args={[dg.radius, tubeR, 12, 48]} />
              <meshBasicMaterial color={color} transparent opacity={isEmphasized ? 0.96 : 0.8} depthTest={false} />
            </mesh>
          );
        }

        if (dg.kind === 'point_set' && Array.isArray(dg.points)) {
          return (
            <group key={it.intent_id}>
              {dg.points.map((pt: number[], idx: number) => (
                <mesh
                  key={`${it.intent_id}-${idx}`}
                  position={[pt[0] - center.x, pt[1] - center.y, pt[2] - center.z]}
                  onPointerOver={(ev) => { ev.stopPropagation(); onHoverIntent(it.intent_id); }}
                  onPointerOut={() => onHoverIntent(null)}
                  onClick={(ev) => { ev.stopPropagation(); handleOverlayClick(it.intent_id); }}
                >
                  <sphereGeometry args={[radiusScale * (isEmphasized ? 2.7 : 2.2), 14, 14]} />
                  <meshBasicMaterial color={color} transparent opacity={isEmphasized ? 0.98 : 0.85} depthTest={false} />
                </mesh>
              ))}
            </group>
          );
        }
        return null;
      })}
    </group>
  );
}

function HeatpipeThermalOverlays3D({
  mesh,
  thermalZones,
}: {
  mesh: V3FaceIndexedMesh;
  thermalZones: V3HeatpipeThermalZones | null | undefined;
}) {
  const center = useMemo(() => new THREE.Vector3(...mesh.center), [mesh.center]);
  if (!thermalZones) return null;

  const sleeves: Array<{ key: string; p0: [number, number, number]; p1: [number, number, number]; r: number; color: string }> = [];
  const hz = thermalZones.heating_zone;
  if (hz && Array.isArray(hz.p_start_3d) && Array.isArray(hz.p_end_3d)) {
    sleeves.push({
      key: 'hp_heat',
      p0: hz.p_start_3d,
      p1: hz.p_end_3d,
      r: Math.max((hz.box_half_width_mm || 4.5) * 0.72, 3.0),
      color: '#ef4444',
    });
  }
  const cz = thermalZones.cooling_zone;
  if (cz && Array.isArray(cz.p_start_3d) && Array.isArray(cz.p_end_3d)) {
    sleeves.push({
      key: 'hp_cool',
      p0: cz.p_start_3d,
      p1: cz.p_end_3d,
      r: Math.max((cz.box_half_width_mm || 5.0) * 0.72, 3.2),
      color: cz.zone_style === 'EN_HATCH' ? '#22c55e' : '#38bdf8',
    });
  }
  if (sleeves.length === 0) return null;

  return (
    <group>
      {sleeves.map((sl) => {
        const s = new THREE.Vector3(sl.p0[0], sl.p0[1], sl.p0[2]).sub(center);
        const e = new THREE.Vector3(sl.p1[0], sl.p1[1], sl.p1[2]).sub(center);
        const dir = e.clone().sub(s);
        const len = dir.length();
        if (len < 1.0) return null;
        const mid = s.clone().add(e).multiplyScalar(0.5);
        const q = new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir.normalize());
        return (
          <mesh key={sl.key} position={mid} quaternion={q}>
            <cylinderGeometry args={[sl.r, sl.r, len, 16, 1, true]} />
            <meshBasicMaterial color={sl.color} transparent opacity={0.34} side={THREE.DoubleSide} depthWrite={false} />
          </mesh>
        );
      })}
    </group>
  );
}

function LiveMeasurePreview3D({
  p1,
  p2,
  diagonal,
}: {
  p1: [number, number, number];
  p2: [number, number, number];
  diagonal: number;
}) {
  const endpointRadius = Math.max(diagonal * 0.011, 0.28);
  const dashSize = Math.max(diagonal * 0.025, 0.8);
  const gapSize = Math.max(diagonal * 0.015, 0.5);

  return (
    <group>
      <Line
        points={[p1, p2]}
        color="#38bdf8"
        lineWidth={2}
        dashed
        dashSize={dashSize}
        gapSize={gapSize}
        depthTest={false}
        transparent
        opacity={0.95}
        renderOrder={999}
      />
      <mesh position={p1} renderOrder={1000}>
        <sphereGeometry args={[endpointRadius, 14, 14]} />
        <meshBasicMaterial color="#38bdf8" depthTest={false} />
      </mesh>
      <mesh position={p2} renderOrder={1000}>
        <sphereGeometry args={[endpointRadius, 14, 14]} />
        <meshBasicMaterial color="#38bdf8" depthTest={false} />
      </mesh>
    </group>
  );
}

export function V3Viewport3D({
  mesh,
  intents,
  selectedIntentIds,
  hoveredIntentId,
  focusedIntentId = null,
  focusedRelatedIds,
  categoryFilter,
  interactionMode,
  pickedFaceIds,
  livePickedPreview,
  externalHighlightFaceIds,
  surfaceZones = [],
  hoveredZoneId = null,
  heatpipeThermalZones = null,
  isLoadingMesh = false,
  onChangeMode,
  onChangeCategory,
  onHoverIntent,
  onToggleIntent,
  onFocusIntents,
  onTogglePickFace,
  onShiftClickFace,
  onAddPreviewIntent,
  onConfirmMeasureFaces,
  onClearPickedFaces,
  onAssignPickedFacesToZone,
}: Props) {
  const [preset, setPreset] = useState<'iso' | 'front' | 'top' | 'right'>('iso');
  const [presetTick, setPresetTick] = useState(0);
  const [hoveredFaceId, setHoveredFaceId] = useState<string | null>(null);
  const [showSurfaceZoneColors, setShowSurfaceZoneColors] = useState(true);
  const [planeCylinderLock, setPlaneCylinderLock] = useState(true);
  const [skippedFilletHint, setSkippedFilletHint] = useState<string | null>(null);

  const faceRangeMap = useMemo(() => {
    const map = new Map<string, V3FaceRange>();
    if (mesh) {
      for (const r of mesh.face_ranges) {
        map.set(r.face_id, r);
      }
    }
    return map;
  }, [mesh]);

  const hasSurfTypeMeta = useMemo(() => {
    if (!mesh) return false;
    return mesh.face_ranges.some((r) => Boolean(r.surf_type || r.surface_type));
  }, [mesh]);

  useEffect(() => {
    if (interactionMode !== 'face_pick' || !planeCylinderLock) {
      setSkippedFilletHint(null);
    }
  }, [interactionMode, planeCylinderLock]);

  const isFaceBlockedByLock = (fr: V3FaceRange | undefined): boolean => {
    if (interactionMode !== 'face_pick' || !planeCylinderLock || !hasSurfTypeMeta || !fr) {
      return false;
    }
    const surfType = String(fr.surf_type ?? fr.surface_type ?? '').toUpperCase();
    if (surfType && surfType !== 'PLANE' && surfType !== 'CYLINDER') {
      return true;
    }
    if (
      surfType === 'CYLINDER' &&
      typeof fr.radius === 'number' &&
      fr.radius <= 1.2 &&
      typeof fr.area === 'number' &&
      fr.area < 4.0
    ) {
      return true;
    }
    return false;
  };

  const { zoneFaceColorMap, zoneFaceLabelMap, hoveredZoneFaceIds } = useMemo(() => {
    const colorMap = new Map<string, [number, number, number]>();
    const labelMap = new Map<string, string>();
    const hovSet = new Set<string>();
    for (const z of surfaceZones) {
      if (!z.enabled) continue;
      const rgb = hexToRgb01(z.color_hex);
      for (const fid of z.face_ids || []) {
        colorMap.set(fid, rgb);
        labelMap.set(fid, z.label);
        if (hoveredZoneId && z.zone_id === hoveredZoneId) {
          hovSet.add(fid);
        }
      }
    }
    return { zoneFaceColorMap: colorMap, zoneFaceLabelMap: labelMap, hoveredZoneFaceIds: hovSet };
  }, [surfaceZones, hoveredZoneId]);

  const faceToIntents = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const it of intents) {
      for (const fid of it.face_ids || []) {
        const list = map.get(fid) || [];
        list.push(it.intent_id);
        map.set(fid, list);
      }
    }
    return map;
  }, [intents]);

  const highlightedFaceIds = useMemo(() => {
    const set = new Set<string>();
    for (const it of intents) {
      if (it.intent_id === hoveredIntentId || selectedIntentIds.has(it.intent_id)) {
        for (const fid of it.face_ids || []) set.add(fid);
      }
    }
    return set;
  }, [intents, hoveredIntentId, selectedIntentIds]);

  const focusedFaceIds = useMemo(() => {
    const set = new Set<string>();
    if (!focusedIntentId && (!focusedRelatedIds || focusedRelatedIds.size === 0)) {
      return set;
    }
    for (const it of intents) {
      if (it.intent_id === focusedIntentId || focusedRelatedIds?.has(it.intent_id)) {
        for (const fid of it.face_ids || []) set.add(fid);
      }
    }
    return set;
  }, [intents, focusedIntentId, focusedRelatedIds]);

  const pickedSet = useMemo(() => new Set(pickedFaceIds), [pickedFaceIds]);

  const handleFaceHover = (fid: string | null) => {
    if (interactionMode === 'face_pick') {
      if (!fid) {
        setHoveredFaceId(null);
        setSkippedFilletHint(null);
        return;
      }
      const fr = faceRangeMap.get(fid);
      if (isFaceBlockedByLock(fr)) {
        setHoveredFaceId(null);
        setSkippedFilletHint('已略過圓角／自由曲面（可關閉濾鏡選取）');
        return;
      }
      setSkippedFilletHint(null);
      setHoveredFaceId(fid);
      return;
    }
    setSkippedFilletHint(null);
    setHoveredFaceId(fid);
    if (fid) {
      const matches = faceToIntents.get(fid);
      onHoverIntent(matches && matches.length > 0 ? matches[0] : null);
    } else {
      onHoverIntent(null);
    }
  };

  const handleFaceClick = (fid: string, shiftKey: boolean) => {
    if (shiftKey && onShiftClickFace) {
      onShiftClickFace(fid);
      return;
    }
    if (interactionMode === 'face_pick') {
      const fr = faceRangeMap.get(fid);
      if (isFaceBlockedByLock(fr)) {
        setSkippedFilletHint('已略過圓角／自由曲面（可關閉濾鏡選取）');
        return;
      }
      setSkippedFilletHint(null);
      onTogglePickFace(fid);
      return;
    }
    const matches = faceToIntents.get(fid);
    if (matches && matches.length > 0) {
      const uniqueMatches = Array.from(new Set(matches));
      if (onFocusIntents) {
        onFocusIntents(uniqueMatches, fid);
      } else {
        onToggleIntent(uniqueMatches[0]);
      }
    }
  };

  const hoveredFaceInfo = useMemo(() => {
    if (!hoveredFaceId) return null;
    return faceRangeMap.get(hoveredFaceId) || null;
  }, [hoveredFaceId, faceRangeMap]);

  const liveMeasurePreview = useMemo(() => {
    if (
      !mesh ||
      interactionMode !== 'face_pick' ||
      pickedFaceIds.length !== 1 ||
      !hoveredFaceId ||
      hoveredFaceId === pickedFaceIds[0]
    ) {
      return null;
    }
    const f1 = faceRangeMap.get(pickedFaceIds[0]);
    const f2 = faceRangeMap.get(hoveredFaceId);
    const c1 = f1?.centroid ?? f1?.center;
    const c2 = f2?.centroid ?? f2?.center;
    if (!Array.isArray(c1) || c1.length < 3 || !Array.isArray(c2) || c2.length < 3) {
      return null;
    }
    const dx = c2[0] - c1[0];
    const dy = c2[1] - c1[1];
    const dz = c2[2] - c1[2];
    const distMm = Math.hypot(dx, dy, dz);
    if (!Number.isFinite(distMm)) return null;
    const p1: [number, number, number] = [
      c1[0] - mesh.center[0],
      c1[1] - mesh.center[1],
      c1[2] - mesh.center[2],
    ];
    const p2: [number, number, number] = [
      c2[0] - mesh.center[0],
      c2[1] - mesh.center[1],
      c2[2] - mesh.center[2],
    ];
    return { p1, p2, distMm };
  }, [mesh, interactionMode, pickedFaceIds, hoveredFaceId, faceRangeMap]);

  return (
    <div style={{ position: 'relative', width: '100%', height: '100%', background: '#111111' }}>
      {/* Top Floating Toolbar */}
      <div
        style={{
          position: 'absolute',
          top: 10,
          left: 12,
          right: 12,
          zIndex: 10,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 8,
          pointerEvents: 'none',
        }}
      >
        <div
          style={{
            display: 'flex',
            background: '#171717',
            border: '1px solid #333333',
            borderRadius: 4,
            overflow: 'hidden',
            pointerEvents: 'auto',
          }}
        >
          <button
            type="button"
            onClick={() => onChangeMode('feature')}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '6px 10px',
              border: 'none',
              borderRight: '1px solid #333333',
              background: interactionMode === 'feature' ? '#2563eb' : '#171717',
              color: interactionMode === 'feature' ? '#ffffff' : '#d4d4d4',
              cursor: 'pointer',
              fontSize: 12,
              fontWeight: 500,
            }}
          >
            <MousePointerClick size={14} />
            <span>特徵點選模式</span>
          </button>
          <button
            type="button"
            onClick={() => onChangeMode('face_pick')}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '6px 10px',
              border: 'none',
              borderRight: '1px solid #333333',
              background: interactionMode === 'face_pick' ? '#0891b2' : '#171717',
              color: interactionMode === 'face_pick' ? '#ffffff' : '#d4d4d4',
              cursor: 'pointer',
              fontSize: 12,
              fontWeight: 500,
            }}
          >
            <Crosshair size={14} />
            <span>自由點面量測 / 表面指定</span>
          </button>
          <button
            type="button"
            title="切換 3D 表面區域著色（烤漆／熱源接觸面／條碼貼附區）"
            onClick={() => setShowSurfaceZoneColors((v) => !v)}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '6px 10px',
              border: 'none',
              background: showSurfaceZoneColors && surfaceZones.some((z) => z.enabled) ? '#15803d' : '#171717',
              color: showSurfaceZoneColors && surfaceZones.some((z) => z.enabled) ? '#ffffff' : '#a3a3a3',
              cursor: 'pointer',
              fontSize: 11,
              fontWeight: 500,
            }}
          >
            <Layers size={13} />
            <span>表面區域著色</span>
          </button>
        </div>

        <div
          style={{
            display: 'flex',
            background: '#171717',
            border: '1px solid #333333',
            borderRadius: 4,
            overflow: 'hidden',
            pointerEvents: 'auto',
          }}
        >
          {(
            [
              ['iso', '等角'],
              ['front', '前視'],
              ['top', '俯視'],
              ['right', '右視'],
            ] as const
          ).map(([id, lbl]) => (
            <button
              key={id}
              type="button"
              onClick={() => {
                setPreset(id);
                setPresetTick((t) => t + 1);
              }}
              style={{
                padding: '6px 9px',
                border: 'none',
                borderRight: '1px solid #262626',
                background: preset === id ? '#262626' : '#171717',
                color: preset === id ? '#ffffff' : '#a3a3a3',
                cursor: 'pointer',
                fontSize: 11,
              }}
            >
              {lbl}
            </button>
          ))}
          <button
            type="button"
            title="置中 Fit"
            onClick={() => setPresetTick((t) => t + 1)}
            style={{
              padding: '6px 8px',
              border: 'none',
              background: '#171717',
              color: '#a3a3a3',
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
            }}
          >
            <Maximize2 size={13} />
          </button>
        </div>
      </div>

      {/* Category Filter Pills */}
      {interactionMode === 'feature' && (
        <div
          style={{
            position: 'absolute',
            top: 48,
            left: 12,
            zIndex: 10,
            display: 'flex',
            gap: 4,
            flexWrap: 'wrap',
          }}
        >
          {CATEGORIES.map(([id, lbl]) => (
            <button
              key={id}
              type="button"
              onClick={() => onChangeCategory(id)}
              style={{
                padding: '3px 8px',
                fontSize: 11,
                borderRadius: 3,
                border: `1px solid ${categoryFilter === id ? '#2563eb' : '#333333'}`,
                background: categoryFilter === id ? '#1e3a8a' : '#171717',
                color: categoryFilter === id ? '#ffffff' : '#a3a3a3',
                cursor: 'pointer',
              }}
            >
              {lbl}
            </button>
          ))}
        </div>
      )}

      {/* Face-Pick Live Bar */}
      {interactionMode === 'face_pick' && (
        <div
          style={{
            position: 'absolute',
            top: 48,
            left: 12,
            zIndex: 10,
            display: 'flex',
            flexDirection: 'column',
            gap: 6,
            padding: '7px 10px',
            background: '#171717',
            border: '1px solid #0891b2',
            borderRadius: 4,
            fontSize: 12,
            maxWidth: 460,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Ruler size={14} color="#22d3ee" />
            <span style={{ color: '#e5e5e5' }}>已選面：{pickedFaceIds.length} / 2</span>
            <button
              type="button"
              disabled={pickedFaceIds.length === 0}
              onClick={onConfirmMeasureFaces}
              style={{
                padding: '4px 10px',
                background: pickedFaceIds.length === 0 ? '#262626' : '#0891b2',
                color: pickedFaceIds.length === 0 ? '#737373' : '#ffffff',
                border: 'none',
                borderRadius: 3,
                cursor: pickedFaceIds.length === 0 ? 'not-allowed' : 'pointer',
                fontSize: 11,
                fontWeight: 600,
              }}
            >
              全部加入標註
            </button>
            {pickedFaceIds.length > 0 && (
              <button
                type="button"
                onClick={onClearPickedFaces}
                style={{
                  padding: '4px 8px',
                  background: '#262626',
                  color: '#d4d4d4',
                  border: '1px solid #404040',
                  borderRadius: 3,
                  cursor: 'pointer',
                  fontSize: 11,
                }}
              >
                清除
              </button>
            )}
          </div>
          {hasSurfTypeMeta && (
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, borderTop: '1px solid #262626', paddingTop: 5 }}>
              <button
                type="button"
                onClick={() => setPlaneCylinderLock((v) => !v)}
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 5,
                  padding: '3px 8px',
                  background: planeCylinderLock ? '#1e3a8a' : '#262626',
                  color: planeCylinderLock ? '#ffffff' : '#a3a3a3',
                  border: `1px solid ${planeCylinderLock ? '#2563eb' : '#404040'}`,
                  borderRadius: 3,
                  cursor: 'pointer',
                  fontSize: 11,
                  fontWeight: 500,
                }}
                title="開啟時僅允許選取平面與圓柱面，自動略過小圓角與自由曲面"
              >
                <Filter size={11} />
                <span>僅鎖定平面／圓柱面（忽略圓角）</span>
                <span style={{ fontSize: 10, color: planeCylinderLock ? '#93c5fd' : '#737373' }}>
                  {planeCylinderLock ? '開' : '關'}
                </span>
              </button>
            </div>
          )}
          {skippedFilletHint && (
            <div
              style={{
                padding: '3px 7px',
                background: '#262112',
                border: '1px solid #a16207',
                borderRadius: 3,
                color: '#fde047',
                fontSize: 10,
              }}
            >
              {skippedFilletHint}
            </div>
          )}
          {onAssignPickedFacesToZone && pickedFaceIds.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5, borderTop: '1px solid #262626', paddingTop: 6 }}>
              <button
                type="button"
                onClick={() => onAssignPickedFacesToZone('PAINT_COATING')}
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '3px 8px',
                  background: '#14532d',
                  color: '#bbf7d0',
                  border: '1px solid #16a34a',
                  borderRadius: 3,
                  cursor: 'pointer',
                  fontSize: 11,
                }}
              >
                <Paintbrush size={11} />
                設為烤漆區域
              </button>
              <button
                type="button"
                onClick={() => onAssignPickedFacesToZone('HEAT_SOURCE_CONTACT')}
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '3px 8px',
                  background: '#7c2d12',
                  color: '#fed7aa',
                  border: '1px solid #ea580c',
                  borderRadius: 3,
                  cursor: 'pointer',
                  fontSize: 11,
                }}
              >
                <Flame size={11} />
                設為熱源接觸面
              </button>
              <button
                type="button"
                onClick={() => onAssignPickedFacesToZone('KEEP_OUT_MASK')}
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '3px 8px',
                  background: '#262626',
                  color: '#e5e5e5',
                  border: '1px solid #525252',
                  borderRadius: 3,
                  cursor: 'pointer',
                  fontSize: 11,
                }}
              >
                <Ban size={11} />
                設為不烤漆／遮噴區
              </button>
            </div>
          )}
          {livePickedPreview.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5, borderTop: '1px solid #262626', paddingTop: 6 }}>
              {livePickedPreview.map((it) => (
                <button
                  key={it.intent_id}
                  type="button"
                  onClick={() => onAddPreviewIntent(it)}
                  style={{
                    padding: '3px 8px',
                    background: '#164e63',
                    color: '#cffafe',
                    border: '1px solid #0891b2',
                    borderRadius: 3,
                    cursor: 'pointer',
                    fontSize: 11,
                  }}
                >
                  + {it.name}
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Live 3D Dashed Measurement Preview Floating HUD Pill */}
      {liveMeasurePreview && (
        <div
          style={{
            position: 'absolute',
            bottom: 44,
            left: '50%',
            transform: 'translateX(-50%)',
            zIndex: 12,
            pointerEvents: 'none',
            display: 'inline-flex',
            alignItems: 'center',
            gap: 6,
            padding: '5px 12px',
            background: '#171717',
            border: '1px solid #38bdf8',
            borderRadius: 4,
            fontSize: 12,
            color: '#e5e5e5',
            whiteSpace: 'nowrap',
            boxShadow: '0 4px 12px rgba(0, 0, 0, 0.5)',
          }}
        >
          <Ruler size={13} color="#38bdf8" />
          <span>
            即時預覽距離：≈{' '}
            <strong style={{ color: '#38bdf8', fontFamily: 'monospace' }}>
              {liveMeasurePreview.distMm.toFixed(2)} mm
            </strong>
            {' — 點擊第 2 面以量測精確特徵'}
          </span>
        </div>
      )}

      {/* Bottom Face Telemetry Bar */}
      <div
        style={{
          position: 'absolute',
          bottom: 10,
          left: 12,
          zIndex: 10,
          padding: '5px 10px',
          background: '#171717',
          border: '1px solid #262626',
          borderRadius: 4,
          fontSize: 11,
          color: '#a3a3a3',
        }}
      >
        {hoveredFaceInfo ? (
          <span>
            Face <strong style={{ color: '#f5f5f5' }}>{hoveredFaceInfo.face_id}</strong> ·{' '}
            {hoveredFaceInfo.surf_type ?? hoveredFaceInfo.surface_type}
            {hoveredFaceInfo.radius != null
              ? ` · R=${hoveredFaceInfo.radius.toFixed(2)} (Ø${(hoveredFaceInfo.radius * 2).toFixed(2)})`
              : ''}
            {typeof hoveredFaceInfo.area === 'number'
              ? ` · 面積 ${hoveredFaceInfo.area.toFixed(1)} mm²`
              : ''}
            {hoveredFaceInfo.is_concave === true
              ? ' · 內凹(孔)'
              : hoveredFaceInfo.is_concave === false
                ? ' · 外凸(軸)'
                : ''}
            {zoneFaceLabelMap.has(hoveredFaceInfo.face_id) ? (
              <span style={{ color: '#4ade80', marginLeft: 6 }}>
                · 區域：{zoneFaceLabelMap.get(hoveredFaceInfo.face_id)}
              </span>
            ) : null}
            {onShiftClickFace ? (
              <span style={{ color: '#93c5fd', marginLeft: 6 }}>
                · Shift+點擊曲面可過濾右側相關特徵
              </span>
            ) : null}
          </span>
        ) : skippedFilletHint ? (
          <span style={{ color: '#fde047' }}>{skippedFilletHint}</span>
        ) : (
          <span>
            {interactionMode === 'face_pick'
              ? `點擊 1 個圓柱/倒角面量測直徑或角度，或點擊 2 個面量測間距／壁厚／中心距${onShiftClickFace ? '；Shift+點擊曲面可過濾右側相關特徵' : ''}`
              : '左鍵點擊模型／特徵可於右側清單定位高亮（不直接勾選）；Shift+點擊曲面可過濾相關特徵'}
          </span>
        )}
      </div>

      {mesh ? (
        <Canvas camera={{ fov: 38, near: 0.05, far: 5000 }}>
          <color attach="background" args={['#111111']} />
          <ambientLight intensity={0.62} />
          <directionalLight position={[120, -100, 160]} intensity={0.95} />
          <directionalLight position={[-120, 120, -80]} intensity={0.45} />
          <CameraController radius={mesh.diagonal * 0.5} preset={preset} presetTick={presetTick} />
          <SolidFaceMesh
            mesh={mesh}
            highlightedFaceIds={highlightedFaceIds}
            focusedFaceIds={focusedFaceIds}
            pickedFaceIds={pickedSet}
            externalHighlightFaceIds={externalHighlightFaceIds}
            hoveredFaceId={hoveredFaceId}
            zoneFaceColorMap={zoneFaceColorMap}
            hoveredZoneFaceIds={hoveredZoneFaceIds}
            showSurfaceZoneColors={showSurfaceZoneColors}
            onHoverFace={handleFaceHover}
            onClickFace={handleFaceClick}
          />
          {showSurfaceZoneColors && (
            <HeatpipeThermalOverlays3D mesh={mesh} thermalZones={heatpipeThermalZones} />
          )}
          {liveMeasurePreview && (
            <LiveMeasurePreview3D
              p1={liveMeasurePreview.p1}
              p2={liveMeasurePreview.p2}
              diagonal={mesh.diagonal}
            />
          )}
          {interactionMode === 'feature' && (
            <FeatureOverlays
              mesh={mesh}
              intents={intents}
              selectedIntentIds={selectedIntentIds}
              hoveredIntentId={hoveredIntentId}
              focusedIntentId={focusedIntentId}
              focusedRelatedIds={focusedRelatedIds}
              categoryFilter={categoryFilter}
              onHoverIntent={onHoverIntent}
              onToggleIntent={onToggleIntent}
              onFocusIntents={onFocusIntents}
            />
          )}
        </Canvas>
      ) : (
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '100%', color: '#737373', fontSize: 13 }}>
          {isLoadingMesh ? '正在建立 3D AAG 實體面網格...' : '請從左側選擇零件以載入 3D AAG 幾何'}
        </div>
      )}
    </div>
  );
}
