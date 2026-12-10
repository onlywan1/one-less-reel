"""Isolated .eprj3 variant derivation, atomic batch replace, close-reopen verification, and rollback."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .eda_bridge import (
    EdaCliError,
    compute_project_hashes,
    eda_session,
    fetch_lib_devices,
    invoke_js,
    resolve_eprj3_path,
    temp_project_copy,
)
from .planner import check_replacement_non_downgrade, load_safety_policy
from .scanner import designator_sort_key
from .spec_parser import extract_resistor_spec_from_eda_props, normalize_lcsc_id, normalize_part_class

RESERVED_SOURCE_UPDATE_KEYS = (
    "Symbol",
    "SymbolName",
    "Device",
    "DeviceName",
    "Devices",
    "Footprint",
    "FootprintName",
    "Footprints",
    "Unique ID",
)

CAPTURE_SNAPSHOT_JS = r"""
async function blobToText(blob) {
  if (!blob) return null;
  if (typeof blob.text === 'function') {
    return await blob.text();
  }
  return await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error || new Error('FileReader failed'));
    reader.readAsText(blob, 'utf-8');
  });
}

function flattenPcbDrc(nodes, out, pathParts) {
  if (!Array.isArray(nodes)) return;
  for (const node of nodes) {
    if (!node || typeof node !== 'object') continue;
    if (Array.isArray(node.list)) {
      const nextPath = node.name ? [...pathParts, String(node.name)] : pathParts;
      flattenPcbDrc(node.list, out, nextPath);
    } else {
      const category = node.errorType || pathParts[0] || 'Unknown';
      const subType = node.errorObjType || pathParts[1] || '';
      const ruleName = node.ruleName || '';
      const layer = node.layer || '';
      const obj1 = node.obj1 ? `${node.obj1.typeName || ''}${node.obj1.suffix || ''}` : '';
      const obj2 = node.obj2 ? `${node.obj2.typeName || ''}${node.obj2.suffix || ''}` : '';
      out.push({ category, subType, ruleName, layer, obj1, obj2 });
    }
  }
}

const project = await eda.dmt_Project.getCurrentProjectInfo();
if (!project || !project.uuid) {
  throw new Error('No active project loaded while capturing board snapshot.');
}
const schList = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
const pcbList = (await eda.dmt_Pcb.getAllPcbsInfo()) || [];

const schematics = [];
for (const sch of schList) {
  const pages = Array.isArray(sch.page) ? sch.page : [];
  const nameTemplatesByUid = {};
  for (const page of pages) {
    const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
    const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId || page.uuid, 25000);
    if (!ready) {
      throw new Error(`Schematic page ${sch.name}/${page.name} not ready within 25000ms.`);
    }
    const comps = (await eda.sch_PrimitiveComponent.getAll()) || [];
    for (const c of comps) {
      if (c.getState_ComponentType && c.getState_ComponentType() !== 'part') continue;
      const uid = c.getState_UniqueId ? c.getState_UniqueId() : null;
      if (uid && !(uid in nameTemplatesByUid)) {
        nameTemplatesByUid[uid] = c.getState_Name ? c.getState_Name() : null;
      }
    }
  }
  if (eda.sch_Document && typeof eda.sch_Document.waitForAllDocsConsistent === 'function') {
    try {
      await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
    } catch (_) {}
  }
  let ercEntries = [];
  if (eda.sch_Drc && typeof eda.sch_Drc.check === 'function') {
    const rawErc = await eda.sch_Drc.check(true, false, true);
    if (Array.isArray(rawErc)) {
      ercEntries = rawErc.map((e) => ({
        type: String(e.type || 'error'),
        code: String(e.code || e.ruleName || e.errorType || ''),
        name: String(e.name || e.title || e.msg || e.description || ''),
        designator: String(e.designator || ''),
      }));
    }
  }
  let netlist = null;
  const blob = await eda.sch_ManufactureData.getNetlistFile(`olr_verify_${sch.name}`, 'EasyEDA');
  const text = await blobToText(blob);
  if (!text) {
    throw new Error(`Failed to export EasyEDA netlist for schematic ${sch.name}.`);
  }
  netlist = JSON.parse(text);
  schematics.push({
    uuid: sch.uuid,
    name: sch.name,
    parentBoardName: sch.parentBoardName || null,
    nameTemplatesByUid,
    ercEntries,
    netlist,
  });
}

const pcbs = [];
for (const pcb of pcbList) {
  const tabId = await eda.dmt_EditorControl.openDocument(pcb.uuid);
  const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId || pcb.uuid, 25000);
  if (!ready) {
    throw new Error(`PCB ${pcb.name} not ready within 25000ms.`);
  }
  const comps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
  const compMap = {};
  for (const c of comps) {
    const des = c.getState_Designator ? c.getState_Designator() : null;
    if (!des) continue;
    const other = c.getState_OtherProperty ? (c.getState_OtherProperty() || {}) : {};
    compMap[String(des)] = {
      designator: String(des),
      uniqueId: c.getState_UniqueId ? c.getState_UniqueId() : null,
      x: c.getState_X ? Number(c.getState_X()) : null,
      y: c.getState_Y ? Number(c.getState_Y()) : null,
      rotation: c.getState_Rotation ? Number(c.getState_Rotation()) : null,
      layer: c.getState_Layer ? c.getState_Layer() : null,
      footprint: other['Footprint'] || (c.getState_Footprint ? String(c.getState_Footprint()) : null),
      supplierId: c.getState_SupplierId ? String(c.getState_SupplierId()) : (other['Supplier Part'] || null),
      partClass: other['JLCPCB Part Class'] || null,
      value: other['Value'] || null,
    };
  }
  const lines = (await eda.pcb_PrimitiveLine.getAll()) || [];
  const vias = (await eda.pcb_PrimitiveVia.getAll()) || [];
  const rawDrc = await eda.pcb_Drc.check(true, false, true);
  const drcViolations = [];
  flattenPcbDrc(rawDrc, drcViolations, []);
  pcbs.push({
    uuid: pcb.uuid,
    name: pcb.name,
    parentBoardName: pcb.parentBoardName || null,
    componentCount: Object.keys(compMap).length,
    components: compMap,
    lineCount: lines.length,
    viaCount: vias.length,
    drcCategoryCount: Array.isArray(rawDrc) ? rawDrc.length : 0,
    drcViolationCount: drcViolations.length,
    drcViolations,
  });
}

return {
  project: {
    uuid: project.uuid,
    friendlyName: project.friendlyName || project.name || null,
  },
  schematics,
  pcbs,
};
"""

APPLY_BATCH_JS = r"""
const args = __CLI__.args || {};
const replacements = Array.isArray(args.replacements) ? args.replacements : [];
const reservedKeys = new Set(Array.isArray(args.reservedKeys) ? args.reservedKeys : []);
const syncPcb = args.syncPcb !== false;

const project = await eda.dmt_Project.getCurrentProjectInfo();
if (!project || !project.uuid) {
  throw new Error('No active project loaded for batch apply.');
}
const schList = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
const pcbList = (await eda.dmt_Pcb.getAllPcbsInfo()) || [];
const schByName = new Map(schList.map((s) => [s.name, s]));

function extractPinXY(pin) {
  if (!pin || typeof pin !== 'object') return null;
  let x = null;
  let y = null;
  if (typeof pin.getState_X === 'function' && typeof pin.getState_Y === 'function') {
    x = Number(pin.getState_X());
    y = Number(pin.getState_Y());
  } else if (pin.connectPoint && typeof pin.connectPoint === 'object') {
    x = Number(pin.connectPoint.x);
    y = Number(pin.connectPoint.y);
  } else {
    x = Number(pin.x);
    y = Number(pin.y);
  }
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
  return { x, y };
}

function pinsNear(a, b, tol) {
  return Math.abs(a.x - b.x) <= tol && Math.abs(a.y - b.y) <= tol;
}

function unorderedTwoPinsMatch(pinsA, pinsB, tol = 0.1) {
  if (!Array.isArray(pinsA) || !Array.isArray(pinsB) || pinsA.length !== 2 || pinsB.length !== 2) {
    return false;
  }
  return (
    (pinsNear(pinsA[0], pinsB[0], tol) && pinsNear(pinsA[1], pinsB[1], tol)) ||
    (pinsNear(pinsA[0], pinsB[1], tol) && pinsNear(pinsA[1], pinsB[0], tol))
  );
}

// Resolve primitiveId cleanly inside the copied project when needed (by uniqueId/designator fallback).
const pageLookup = new Map();
const pageUuidByKey = new Map();
for (const sch of schList) {
  for (const page of (sch.page || [])) {
    pageUuidByKey.set(`${sch.name}::${page.name}`, page.uuid);
    const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
    const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId || page.uuid, 25000);
    if (!ready) {
      throw new Error(`Schematic page ${sch.name}/${page.name} not ready within 25000ms.`);
    }
    const comps = (await eda.sch_PrimitiveComponent.getAll()) || [];
    for (const c of comps) {
      if (c.getState_ComponentType && c.getState_ComponentType() !== 'part') continue;
      const uid = c.getState_UniqueId ? c.getState_UniqueId() : null;
      const des = c.getState_Designator ? c.getState_Designator() : null;
      const pid = c.getState_PrimitiveId ? c.getState_PrimitiveId() : null;
      if (uid) {
        pageLookup.set(`${sch.name}::uid::${uid}`, { schematicName: sch.name, pageName: page.name, primitiveId: pid, designator: des });
      }
      if (des) {
        pageLookup.set(`${sch.name}::des::${des}`, { schematicName: sch.name, pageName: page.name, primitiveId: pid, designator: des });
      }
    }
  }
}

const steps = [];
const touchedSchematics = new Set();

for (let i = 0; i < replacements.length; i += 1) {
  const rep = replacements[i];
  const stepNum = i + 1;
  const schName = rep.schematic_name;
  let pageName = rep.page_name;
  let primitiveId = rep.primitive_id;

  if (!rep.force_raw_primitive_id) {
    const byUid = rep.unique_id ? pageLookup.get(`${schName}::uid::${rep.unique_id}`) : null;
    const byDes = rep.designator ? pageLookup.get(`${schName}::des::${rep.designator}`) : null;
    const resolved = byUid || byDes;
    if (resolved && resolved.primitiveId) {
      pageName = resolved.pageName;
      primitiveId = resolved.primitiveId;
    }
  }

  let prevNameTemplate = null;
  if (!rep.force_raw_primitive_id) {
    const beforeGet = await eda.sch_SourcePrimitiveComponent.get({
      projectId: project.uuid,
      schematicName: schName,
      pageName,
      primitiveId,
    });
    if (beforeGet && beforeGet.ok && beforeGet.value && beforeGet.value.properties) {
      prevNameTemplate = beforeGet.value.properties['Name'] ?? null;
    }
  }

  const replaceResp = await eda.sch_SourcePrimitiveComponent.replace({
    projectId: project.uuid,
    schematicName: schName,
    pageName,
    primitiveId,
    libraryUuid: rep.library_uuid,
    name: rep.device_name,
  });

  let replaceMethod = 'source_replace';
  let legacyMeta = null;
  let restoredNameTemplate = false;
  let afterProps = {};

  if (!replaceResp || replaceResp.ok !== true) {
    const replaceErrMsg = String(
      replaceResp && replaceResp.error && replaceResp.error.message
        ? replaceResp.error.message
        : ''
    );
    const isLegacyUnboundSymbol =
      !rep.force_raw_primitive_id && replaceErrMsg.includes('未绑定符号');

    const failStep = (message, extra = {}) => {
      steps.push({
        step: stepNum,
        designator: rep.designator,
        primitiveId,
        schematicName: schName,
        pageName,
        sourceLcsc: rep.source_lcsc,
        targetLcsc: rep.target_lcsc,
        method: isLegacyUnboundSymbol ? 'legacy_pin_verified_swap' : 'source_replace',
        ok: false,
        response: replaceResp || null,
        ...extra,
      });
      return {
        ok: false,
        failedStep: stepNum,
        error: message,
        steps,
      };
    };

    if (!isLegacyUnboundSymbol) {
      return failStep(`replace failed at step ${stepNum} (${rep.designator} -> ${rep.target_lcsc})`);
    }

    // Strict fallback for legacy imported (.epro/.eprj) 2-pin resistors lacking v4.1 Symbol bindings:
    // require exact 2-pin endpoint overlap (<= 0.1 unit) and preserve Unique ID + Designator.
    const pageUuid = pageUuidByKey.get(`${schName}::${pageName}`);
    if (!pageUuid) {
      return failStep(`legacy fallback could not resolve pageUuid for ${schName}/${pageName}`);
    }
    const openTab = await eda.dmt_EditorControl.openDocument(pageUuid);
    const pageReady = await eda.dmt_EditorControl.waitForDocumentReady(openTab || pageUuid, 25000);
    if (!pageReady) {
      return failStep(`legacy fallback page ${schName}/${pageName} not ready within 25000ms`);
    }
    const canvasComps = (await eda.sch_PrimitiveComponent.getAll()) || [];
    const oldComp = canvasComps.find(
      (c) => c && typeof c.getState_PrimitiveId === 'function' && c.getState_PrimitiveId() === primitiveId
    );
    if (!oldComp) {
      return failStep(`legacy fallback could not locate canvas component ${primitiveId} (${rep.designator})`);
    }
    const oldX = Number(oldComp.getState_X());
    const oldY = Number(oldComp.getState_Y());
    const oldRot = Number(oldComp.getState_Rotation ? oldComp.getState_Rotation() : 0);
    const oldMirror = Boolean(oldComp.getState_Mirror && oldComp.getState_Mirror());
    const oldUid = oldComp.getState_UniqueId ? String(oldComp.getState_UniqueId() || '').trim() : '';
    const rawOldPins = (await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(primitiveId)) || [];
    const oldPins = rawOldPins.map(extractPinXY).filter(Boolean);
    if (!Number.isFinite(oldX) || !Number.isFinite(oldY) || !Number.isFinite(oldRot)) {
      return failStep(`legacy fallback invalid source transform for ${rep.designator}`, { oldX, oldY, oldRot });
    }
    if (!oldUid) {
      return failStep(`legacy fallback missing source Unique ID for ${rep.designator}; refusing to break PCB link`);
    }
    if (oldPins.length !== 2) {
      return failStep(
        `legacy fallback requires exactly 2 valid pin coordinates for ${rep.designator}, got ${oldPins.length}`,
        { oldPins }
      );
    }

    const candRotations = [oldRot, (((oldRot + 180) % 360) + 360) % 360];
    let matchedPid = null;
    let matchedRot = null;
    let matchedProps = {};
    const trialAttempts = [];
    for (const candRot of candRotations) {
      const addResp = await eda.sch_SourcePrimitiveComponent.add({
        projectId: project.uuid,
        schematicName: schName,
        pageName,
        libraryUuid: rep.library_uuid,
        name: rep.device_name,
        x: oldX,
        y: oldY,
        rotation: candRot,
        mirror: oldMirror,
        designator: `${rep.designator}__OLR_TMP_${stepNum}`,
      });
      if (!addResp || addResp.ok !== true) {
        return failStep(`legacy fallback add failed for ${rep.designator} at rot=${candRot}`, {
          candRot,
          addResp: addResp || null,
        });
      }
      const trialPid = typeof addResp.value === 'string'
        ? addResp.value
        : (addResp.value && addResp.value.primitiveId ? String(addResp.value.primitiveId) : null);
      if (!trialPid) {
        return failStep(`legacy fallback add returned no primitiveId for ${rep.designator}`, { addResp });
      }
      const trialGet = await eda.sch_SourcePrimitiveComponent.get({
        projectId: project.uuid,
        schematicName: schName,
        pageName,
        primitiveId: trialPid,
      });
      let rawTrialPins = (trialGet && trialGet.ok && trialGet.value && Array.isArray(trialGet.value.pins))
        ? trialGet.value.pins
        : [];
      if (rawTrialPins.length === 0 && eda.sch_SourcePin && typeof eda.sch_SourcePin.getGeometry === 'function') {
        const geomResp = await eda.sch_SourcePin.getGeometry({
          projectId: project.uuid,
          schematicName: schName,
          pageName,
          primitiveId: trialPid,
        });
        if (geomResp && geomResp.ok && Array.isArray(geomResp.value)) {
          rawTrialPins = geomResp.value;
        }
      }
      const trialPins = rawTrialPins.map(extractPinXY).filter(Boolean);
      const trialProps = (trialGet && trialGet.ok && trialGet.value && trialGet.value.properties)
        ? trialGet.value.properties
        : {};
      const matched = unorderedTwoPinsMatch(oldPins, trialPins, 0.1);
      trialAttempts.push({ candRot, trialPid, trialPins, matched });
      if (matched) {
        const trialLcsc = String(trialProps['Supplier Part'] || '').trim().toUpperCase();
        if (trialLcsc && trialLcsc !== String(rep.target_lcsc).trim().toUpperCase()) {
          await eda.sch_SourcePrimitiveComponent.remove({
            projectId: project.uuid,
            schematicName: schName,
            pageName,
            primitiveId: trialPid,
            withWires: false,
          });
          return failStep(
            `legacy fallback Supplier Part mismatch for ${rep.designator}: expected ${rep.target_lcsc}, got ${trialLcsc}`,
            { trialAttempts }
          );
        }
        matchedPid = trialPid;
        matchedRot = candRot;
        matchedProps = trialProps;
        break;
      }
      await eda.sch_SourcePrimitiveComponent.remove({
        projectId: project.uuid,
        schematicName: schName,
        pageName,
        primitiveId: trialPid,
        withWires: false,
      });
    }

    if (!matchedPid) {
      return failStep(
        `legacy fallback pin geometry mismatch for ${rep.designator}; refusing to place misaligned replacement`,
        { oldPins, trialAttempts }
      );
    }

    const oldPid = primitiveId;
    const rmResp = await eda.sch_SourcePrimitiveComponent.remove({
      projectId: project.uuid,
      schematicName: schName,
      pageName,
      primitiveId: oldPid,
      withWires: false,
    });
    if (!rmResp || rmResp.ok !== true) {
      return failStep(`legacy fallback remove old primitive ${oldPid} failed for ${rep.designator}`, {
        rmResp: rmResp || null,
        matchedPid,
      });
    }

    const cleanProps = {};
    for (const [k, v] of Object.entries(matchedProps)) {
      if (!reservedKeys.has(k) && v !== undefined && v !== null) {
        cleanProps[k] = v;
      }
    }
    cleanProps['Designator'] = rep.designator;
    if (prevNameTemplate === '={Value}' && cleanProps['Name'] !== '={Value}') {
      cleanProps['Name'] = '={Value}';
      restoredNameTemplate = true;
    }
    const updLegacy = await eda.sch_SourcePrimitiveComponent.update({
      projectId: project.uuid,
      schematicName: schName,
      pageName,
      primitiveId: matchedPid,
      properties: cleanProps,
    });
    if (!updLegacy || updLegacy.ok !== true) {
      return failStep(`legacy fallback update failed for ${rep.designator}`, {
        updLegacy: updLegacy || null,
        matchedPid,
      });
    }

    const legacyPersist = await eda.sch_SourceDocument.waitForPersistReady({
      projectId: project.uuid,
      timeoutMs: 25000,
    });
    if (legacyPersist && legacyPersist.timeout) {
      return failStep(`legacy fallback waitForPersistReady timed out for ${rep.designator}`, { legacyPersist });
    }
    const syncTab = await eda.dmt_EditorControl.openDocument(pageUuid);
    await eda.dmt_EditorControl.waitForDocumentReady(syncTab || pageUuid, 25000);
    if (eda.sch_Document && typeof eda.sch_Document.waitForAllDocsConsistent === 'function') {
      const legacyCons = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
      if (legacyCons && legacyCons.timeout) {
        return failStep(`legacy fallback waitForAllDocsConsistent timed out for ${rep.designator}`, { legacyCons });
      }
    }

    await eda.sch_PrimitiveComponent.modify(matchedPid, {
      uniqueId: oldUid,
      designator: rep.designator,
    });
    if (eda.sch_Document && typeof eda.sch_Document.waitForAllDocsConsistent === 'function') {
      await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
    }
    const findUpdatedComp = async () => {
      const list = (await eda.sch_PrimitiveComponent.getAll()) || [];
      return (
        list.find((c) => c && c.getState_PrimitiveId && c.getState_PrimitiveId() === matchedPid) ||
        list.find((c) => c && c.getState_UniqueId && c.getState_UniqueId() === oldUid) ||
        null
      );
    };
    let updatedComp = await findUpdatedComp();
    let gotUid = updatedComp && updatedComp.getState_UniqueId ? String(updatedComp.getState_UniqueId() || '') : '';
    let gotDes = updatedComp && updatedComp.getState_Designator ? String(updatedComp.getState_Designator() || '') : '';
    if (updatedComp && (gotUid !== oldUid || gotDes !== rep.designator)) {
      if (typeof updatedComp.setState_UniqueId === 'function') {
        updatedComp.setState_UniqueId(oldUid);
      }
      if (typeof updatedComp.setState_Designator === 'function') {
        updatedComp.setState_Designator(rep.designator);
      }
      if (typeof updatedComp.done === 'function') {
        await updatedComp.done();
      }
      updatedComp = await findUpdatedComp();
      gotUid = updatedComp && updatedComp.getState_UniqueId ? String(updatedComp.getState_UniqueId() || '') : '';
      gotDes = updatedComp && updatedComp.getState_Designator ? String(updatedComp.getState_Designator() || '') : '';
    }
    if (!updatedComp || gotUid !== oldUid || gotDes !== rep.designator) {
      return failStep(
        `legacy fallback failed to restore Unique ID/Designator for ${rep.designator} (expected ${oldUid}/${rep.designator}, got ${gotUid}/${gotDes})`,
        { matchedPid, oldUid, gotUid, gotDes }
      );
    }
    const midSaved = await eda.sch_Document.save();
    if (!midSaved) {
      return failStep(`legacy fallback sch_Document.save() returned false for ${rep.designator}`, { matchedPid });
    }
    await eda.sch_SourceDocument.waitForPersistReady({
      projectId: project.uuid,
      timeoutMs: 25000,
    });

    primitiveId = updatedComp.getState_PrimitiveId ? String(updatedComp.getState_PrimitiveId()) : matchedPid;
    replaceMethod = 'legacy_pin_verified_swap';
    afterProps = { ...matchedProps, ...cleanProps };
    legacyMeta = {
      matchedRotation: matchedRot,
      replacedOldPrimitiveId: oldPid,
      preservedUniqueId: oldUid,
      oldPins,
      legacyReplaceError: replaceErrMsg,
    };
  }

  touchedSchematics.add(schName);
  if (replaceMethod === 'source_replace') {
    const afterGet = await eda.sch_SourcePrimitiveComponent.get({
      projectId: project.uuid,
      schematicName: schName,
      pageName,
      primitiveId,
    });
    afterProps = (afterGet && afterGet.ok && afterGet.value && afterGet.value.properties)
      ? afterGet.value.properties
      : {};
    const afterLcsc = String(afterProps['Supplier Part'] || '').trim().toUpperCase();
    if (afterLcsc && afterLcsc !== String(rep.target_lcsc).trim().toUpperCase()) {
      steps.push({
        step: stepNum,
        designator: rep.designator,
        primitiveId,
        sourceLcsc: rep.source_lcsc,
        targetLcsc: rep.target_lcsc,
        method: replaceMethod,
        ok: false,
        error: `post-replace Supplier Part mismatch: expected ${rep.target_lcsc}, got ${afterLcsc}`,
      });
      return {
        ok: false,
        failedStep: stepNum,
        error: `Supplier Part mismatch at step ${stepNum} (${rep.designator})`,
        steps,
      };
    }

    if (prevNameTemplate === '={Value}' && afterProps['Name'] !== '={Value}') {
      const cleanProps = {};
      for (const [k, v] of Object.entries(afterProps)) {
        if (!reservedKeys.has(k) && v !== undefined && v !== null) {
          cleanProps[k] = v;
        }
      }
      cleanProps['Name'] = '={Value}';
      const upd = await eda.sch_SourcePrimitiveComponent.update({
        projectId: project.uuid,
        schematicName: schName,
        pageName,
        primitiveId,
        properties: cleanProps,
      });
      restoredNameTemplate = Boolean(upd && upd.ok);
    }
  }

  steps.push({
    step: stepNum,
    designator: rep.designator,
    primitiveId,
    schematicName: schName,
    pageName,
    sourceLcsc: rep.source_lcsc,
    targetLcsc: rep.target_lcsc,
    deviceName: rep.device_name,
    method: replaceMethod,
    ...(legacyMeta || {}),
    prevNameTemplate,
    afterNameTemplate: restoredNameTemplate ? '={Value}' : (afterProps['Name'] ?? null),
    restoredNameTemplate,
    ok: true,
  });
}

const persist1 = await eda.sch_SourceDocument.waitForPersistReady({
  projectId: project.uuid,
  timeoutMs: 25000,
});
if (persist1 && persist1.timeout) {
  return { ok: false, error: 'waitForPersistReady timed out after batch replace', persist1, steps };
}

const savedSchematics = [];
for (const schName of touchedSchematics) {
  const sch = schByName.get(schName);
  if (!sch || !sch.page || !sch.page.length) continue;
  const tabId = await eda.dmt_EditorControl.openDocument(sch.page[0].uuid);
  await eda.dmt_EditorControl.waitForDocumentReady(tabId || sch.page[0].uuid, 25000);
  if (eda.sch_Document && typeof eda.sch_Document.waitForAllDocsConsistent === 'function') {
    const cons = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
    if (cons && cons.timeout) {
      return { ok: false, error: `waitForAllDocsConsistent timed out on ${schName}`, consistent: cons, steps };
    }
  }
  const saved = await eda.sch_Document.save();
  if (!saved) {
    return { ok: false, error: `eda.sch_Document.save() returned false for ${schName}`, steps };
  }
  savedSchematics.push({ schematicName: schName, saved: true });
}

const touchedUids = new Set();
const touchedDesignators = new Set();
for (const rep of replacements) {
  if (rep.unique_id) touchedUids.add(String(rep.unique_id));
  if (rep.designator) touchedDesignators.add(String(rep.designator));
}
for (const st of steps) {
  if (st.preservedUniqueId) touchedUids.add(String(st.preservedUniqueId));
  if (st.designator) touchedDesignators.add(String(st.designator));
}

const sameAngle = (a, b, tol = 0.01) => {
  if (!Number.isFinite(a) || !Number.isFinite(b)) return a === b;
  const diff = Math.abs((((a - b) % 360) + 540) % 360 - 180);
  return diff <= tol;
};

const syncedPcbs = [];
if (syncPcb && pcbList.length > 0) {
  for (const pcb of pcbList) {
    const matchedSch = schList.find(
      (s) => touchedSchematics.has(s.name) && (
        (pcb.parentBoardName && s.parentBoardName === pcb.parentBoardName) || schList.length === 1
      )
    );
    if (!matchedSch) continue;
    const tabId = await eda.dmt_EditorControl.openDocument(pcb.uuid);
    const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId || pcb.uuid, 25000);
    if (!ready) {
      return { ok: false, error: `PCB ${pcb.name} not ready before importChanges`, steps };
    }
    const prePcbComps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
    const preByUid = new Map();
    const dupUids = new Set();
    for (const c of prePcbComps) {
      const uid = c && c.getState_UniqueId ? String(c.getState_UniqueId() || '').trim() : '';
      const des = c && c.getState_Designator ? String(c.getState_Designator() || '').trim() : '';
      if (!uid || !des) continue;
      if (preByUid.has(uid)) {
        dupUids.add(uid);
      } else {
        preByUid.set(uid, {
          designator: des,
          x: c.getState_X ? Number(c.getState_X()) : null,
          y: c.getState_Y ? Number(c.getState_Y()) : null,
          rotation: c.getState_Rotation ? Number(c.getState_Rotation()) : null,
          layer: c.getState_Layer ? c.getState_Layer() : null,
        });
      }
    }
    for (const dup of dupUids) preByUid.delete(dup);

    const imported = await eda.pcb_Document.importChanges(matchedSch.uuid, true);
    if (!imported) {
      return { ok: false, error: `pcb_Document.importChanges failed for ${pcb.name} from ${matchedSch.name}`, steps };
    }

    // Preserve pre-existing PCB-only designator edits on untouched components so importChanges
    // only mutates the resistors explicitly planned for replacement.
    const preservedUntouchedDesignators = [];
    const postPcbComps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
    const occupiedDes = new Set(
      postPcbComps
        .map((c) => (c && c.getState_Designator ? String(c.getState_Designator() || '').trim() : ''))
        .filter(Boolean)
    );
    for (const c of postPcbComps) {
      const uid = c && c.getState_UniqueId ? String(c.getState_UniqueId() || '').trim() : '';
      const curDes = c && c.getState_Designator ? String(c.getState_Designator() || '').trim() : '';
      if (!uid || !curDes || touchedUids.has(uid) || touchedDesignators.has(curDes)) continue;
      const prev = preByUid.get(uid);
      if (!prev || prev.designator === curDes || touchedDesignators.has(prev.designator)) continue;
      const curX = c.getState_X ? Number(c.getState_X()) : null;
      const curY = c.getState_Y ? Number(c.getState_Y()) : null;
      const curRot = c.getState_Rotation ? Number(c.getState_Rotation()) : null;
      const curLayer = c.getState_Layer ? c.getState_Layer() : null;
      const posSame =
        prev.x !== null && curX !== null && Math.abs(prev.x - curX) <= 0.01 &&
        prev.y !== null && curY !== null && Math.abs(prev.y - curY) <= 0.01 &&
        sameAngle(prev.rotation, curRot) &&
        prev.layer === curLayer;
      if (!posSame || occupiedDes.has(prev.designator)) continue;
      const pid = c.getState_PrimitiveId ? c.getState_PrimitiveId() : null;
      if (!pid) continue;
      await eda.pcb_PrimitiveComponent.modify(pid, { designator: prev.designator });
      occupiedDes.delete(curDes);
      occupiedDes.add(prev.designator);
      preservedUntouchedDesignators.push({
        uniqueId: uid,
        schematicDesignator: curDes,
        preservedPcbDesignator: prev.designator,
      });
    }

    const saved = await eda.pcb_Document.save();
    if (!saved) {
      return { ok: false, error: `eda.pcb_Document.save() returned false for ${pcb.name}`, steps };
    }
    await new Promise((resolve) => setTimeout(resolve, 600));
    syncedPcbs.push({
      pcbName: pcb.name,
      schematicName: matchedSch.name,
      imported: true,
      preservedUntouchedDesignators,
      saved: true,
    });
  }
}

const persist2 = await eda.sch_SourceDocument.waitForPersistReady({
  projectId: project.uuid,
  timeoutMs: 25000,
});
if (persist2 && persist2.timeout) {
  return { ok: false, error: 'Final waitForPersistReady timed out after PCB sync', persist2, steps };
}

return {
  ok: true,
  projectUuid: project.uuid,
  steps,
  savedSchematics,
  syncedPcbs,
};
"""

def _move_retry(src: Path, dst: Path, delays: tuple[float, ...] = (0.25, 0.5, 1.0)) -> None:
    """Move a directory with short backoff retries for transient Windows file-handle locks."""
    for attempt in range(len(delays) + 1):
        try:
            shutil.move(str(src), str(dst))
            return
        except OSError:
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _rmtree_retry(path: Path, delays: tuple[float, ...] = (0.25, 0.5, 1.0), ignore_errors: bool = False) -> None:
    """Remove a directory tree with short backoff retries for transient Windows file-handle locks."""
    if not path.exists():
        return
    for attempt in range(len(delays) + 1):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt >= len(delays):
                if ignore_errors:
                    shutil.rmtree(path, ignore_errors=True)
                    return
                raise
            time.sleep(delays[attempt])


def _is_overlapping_path(first: Path, second: Path) -> bool:
    a = Path(os.path.normcase(str(first.resolve())))
    b = Path(os.path.normcase(str(second.resolve())))
    return a == b or a in b.parents or b in a.parents


def _default_variant_dir(source_dir: Path) -> Path:
    return source_dir.parent / f"{source_dir.name}_lowcost"


def manifest_path_for_variant(variant_dir: str | Path) -> Path:
    vdir = Path(variant_dir).expanduser().resolve()
    return vdir.parent / f"{vdir.name}.olr_manifest.json"


def _diff_hashes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(k for k in (set(before) | set(after)) if before.get(k) != after.get(k))


def _erc_counter(entries: list[dict[str, Any]]) -> tuple[dict[str, int], Counter[tuple[str, str, str, str]]]:
    by_type = Counter(str(e.get("type") or "error") for e in entries)
    counts = {
        "fatal_error": int(by_type.get("fatalError", 0)),
        "error": int(by_type.get("error", 0)),
        "warn": int(by_type.get("warn", 0)),
        "total": len(entries),
    }
    bag = Counter(
        (
            str(e.get("type") or ""),
            str(e.get("code") or ""),
            str(e.get("name") or ""),
            str(e.get("designator") or ""),
        )
        for e in entries
    )
    return counts, bag


def _drc_bag(violations: list[dict[str, Any]]) -> Counter[tuple[str, str, str, str]]:
    return Counter(
        (
            str(v.get("category") or ""),
            str(v.get("subType") or ""),
            str(v.get("ruleName") or ""),
            str(v.get("layer") or ""),
        )
        for v in violations
    )


def _extract_connectivity(netlist: dict[str, Any]) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]]]:
    """Return (designator -> {pin_number: net}, designator -> bom_props)."""
    comps = (netlist or {}).get("components") or {}
    conn: dict[str, dict[str, str]] = {}
    bom: dict[str, dict[str, Any]] = {}
    for uid, entry in comps.items():
        if not isinstance(entry, dict):
            continue
        props = entry.get("props") or {}
        des = str(props.get("Designator") or uid).strip()
        pin_map = entry.get("pinInfoMap") or {}
        pins: dict[str, str] = {}
        for pkey, pinfo in pin_map.items():
            if not isinstance(pinfo, dict):
                continue
            pnum = str(pinfo.get("number") or pkey).strip()
            net = str(pinfo.get("net") or "").strip()
            pins[pnum] = net
        conn[des] = pins
        bom[des] = {
            "unique_id": uid,
            "designator": des,
            "lcsc": normalize_lcsc_id(props.get("Supplier Part")),
            "mfr": str(props.get("Manufacturer Part") or props.get("DeviceName") or "").strip() or None,
            "value": props.get("Value"),
            "part_class": normalize_part_class(props.get("JLCPCB Part Class")),
            "add_into_bom": str(props.get("Add into BOM", "yes")).strip().lower() in ("yes", "true", "1"),
        }
    return conn, bom


def _angle_diff_deg(a: float | None, b: float | None) -> float:
    if a is None or b is None:
        return 0.0 if a == b else 999.0
    delta = abs((a - b) % 360.0)
    return min(delta, 360.0 - delta)


def compare_board_snapshots(
    baseline: dict[str, Any],
    variant: dict[str, Any],
    planned_replacements: list[dict[str, Any]] | None = None,
    *,
    coord_tol: float = 1e-3,
    angle_tol: float = 1e-3,
    check_pcb_supplier: bool = True,
) -> dict[str, Any]:
    """Strictly compare pre-edit and close-reopen post-edit SCH/PCB snapshots."""
    enforce_plan = planned_replacements is not None
    expected_by_sch: dict[str, dict[str, str]] = {}
    expected_all: dict[str, str] = {}
    for rep in planned_replacements or ():
        sch_name = str(rep.get("schematic_name") or "")
        des = str(rep.get("designator") or "")
        tgt = str((rep.get("target") or {}).get("lcsc") or rep.get("target_lcsc") or "").upper()
        if des and tgt:
            expected_by_sch.setdefault(sch_name, {})[des] = tgt
            expected_all[des] = tgt

    failures: list[str] = []
    bom_diff: list[dict[str, Any]] = []
    schematic_checks: list[dict[str, Any]] = []

    base_schs = {s["name"]: s for s in baseline.get("schematics") or []}
    var_schs = {s["name"]: s for s in variant.get("schematics") or []}
    if set(base_schs) != set(var_schs):
        failures.append(f"schematic_set_changed: {sorted(base_schs)} -> {sorted(var_schs)}")

    for sch_name in sorted(set(base_schs) & set(var_schs)):
        b_sch = base_schs[sch_name]
        v_sch = var_schs[sch_name]
        expected_map = expected_by_sch.get(sch_name, {})

        b_erc_cnt, b_erc_bag = _erc_counter(b_sch.get("ercEntries") or [])
        v_erc_cnt, v_erc_bag = _erc_counter(v_sch.get("ercEntries") or [])
        new_erc = [
            {"type": t, "code": c, "name": n, "designator": d, "delta": cnt}
            for (t, c, n, d), cnt in sorted((v_erc_bag - b_erc_bag).items())
        ]
        if new_erc:
            failures.append(f"{sch_name}: {len(new_erc)} new ERC item(s) introduced")

        b_conn, b_bom = _extract_connectivity(b_sch.get("netlist") or {})
        v_conn, v_bom = _extract_connectivity(v_sch.get("netlist") or {})
        pin_exact_mismatches: list[dict[str, Any]] = []
        functional_net_mismatches: list[dict[str, Any]] = []

        if set(b_conn) != set(v_conn):
            failures.append(
                f"{sch_name}: component designator set changed "
                f"(removed={sorted(set(b_conn) - set(v_conn))}, added={sorted(set(v_conn) - set(b_conn))})"
            )

        for des in sorted(set(b_conn) & set(v_conn), key=designator_sort_key):
            bp, vp = b_conn[des], v_conn[des]
            if bp != vp:
                pin_exact_mismatches.append({"designator": des, "before": bp, "after": vp})
                is_replaced_two_pin = des in expected_map and len(bp) == 2 and len(vp) == 2
                if not (is_replaced_two_pin and sorted(bp.values()) == sorted(vp.values())):
                    functional_net_mismatches.append({"designator": des, "before": bp, "after": vp})

        if functional_net_mismatches:
            failures.append(f"{sch_name}: netlist mismatch on {[m['designator'] for m in functional_net_mismatches]}")

        unexpected_bom_changes: list[dict[str, Any]] = []
        missing_target_updates: list[dict[str, Any]] = []
        name_template_regressions: list[dict[str, Any]] = []
        b_tpls = b_sch.get("nameTemplatesByUid") or {}
        v_tpls = v_sch.get("nameTemplatesByUid") or {}

        for des in sorted(set(b_bom) & set(v_bom), key=designator_sort_key):
            bb, vb = b_bom[des], v_bom[des]
            if bb["lcsc"] != vb["lcsc"]:
                entry = {
                    "schematic_name": sch_name,
                    "designator": des,
                    "before_lcsc": bb["lcsc"],
                    "after_lcsc": vb["lcsc"],
                    "before_mfr": bb["mfr"],
                    "after_mfr": vb["mfr"],
                    "before_class": bb["part_class"],
                    "after_class": vb["part_class"],
                }
                bom_diff.append(entry)
                if enforce_plan and expected_map.get(des) != vb["lcsc"]:
                    unexpected_bom_changes.append({**entry, "expected_lcsc": expected_map.get(des)})
            elif des in expected_map and expected_map[des] != vb["lcsc"]:
                missing_target_updates.append(
                    {"designator": des, "actual_lcsc": vb["lcsc"], "expected_lcsc": expected_map[des]}
                )

            if des in expected_map:
                bt = b_tpls.get(bb["unique_id"])
                vt = v_tpls.get(vb["unique_id"])
                if bt == "={Value}" and vt != "={Value}":
                    name_template_regressions.append({"designator": des, "before": bt, "after": vt})

        for des, exp_lcsc in sorted(expected_map.items(), key=lambda kv: designator_sort_key(kv[0])):
            if des not in v_bom:
                missing_target_updates.append({"designator": des, "actual_lcsc": None, "expected_lcsc": exp_lcsc})

        if unexpected_bom_changes:
            failures.append(f"{sch_name}: unexpected BOM change on {[x['designator'] for x in unexpected_bom_changes]}")
        if missing_target_updates:
            failures.append(f"{sch_name}: missing target replacement on {[x['designator'] for x in missing_target_updates]}")
        if name_template_regressions:
            failures.append(
                f"{sch_name}: Name='={{Value}}' lost on {[x['designator'] for x in name_template_regressions]}"
            )

        schematic_checks.append(
            {
                "schematic_name": sch_name,
                "erc_before": b_erc_cnt,
                "erc_after": v_erc_cnt,
                "new_erc_items": new_erc,
                "erc_zero_new": len(new_erc) == 0,
                "netlist_pin_exact": len(pin_exact_mismatches) == 0,
                "netlist_equivalent": len(functional_net_mismatches) == 0,
                "pin_exact_mismatches": pin_exact_mismatches,
                "functional_net_mismatches": functional_net_mismatches,
                "unexpected_bom_changes": unexpected_bom_changes,
                "missing_target_updates": missing_target_updates,
                "name_template_regressions": name_template_regressions,
            }
        )

    pcb_checks: list[dict[str, Any]] = []
    base_pcbs = {p["name"]: p for p in baseline.get("pcbs") or []}
    var_pcbs = {p["name"]: p for p in variant.get("pcbs") or []}
    if set(base_pcbs) != set(var_pcbs):
        failures.append(f"pcb_set_changed: {sorted(base_pcbs)} -> {sorted(var_pcbs)}")

    for pcb_name in sorted(set(base_pcbs) & set(var_pcbs)):
        bp = base_pcbs[pcb_name]
        vp = var_pcbs[pcb_name]
        line_delta = int(vp.get("lineCount", 0)) - int(bp.get("lineCount", 0))
        via_delta = int(vp.get("viaCount", 0)) - int(bp.get("viaCount", 0))
        b_drc_bag = _drc_bag(bp.get("drcViolations") or [])
        v_drc_bag = _drc_bag(vp.get("drcViolations") or [])
        new_drc = [
            {"category": c, "sub_type": st, "rule_name": r, "layer": ly, "delta": cnt}
            for (c, st, r, ly), cnt in sorted((v_drc_bag - b_drc_bag).items())
        ]
        drc_total_delta = int(vp.get("drcViolationCount", 0)) - int(bp.get("drcViolationCount", 0))

        b_comps = bp.get("components") or {}
        v_comps = vp.get("components") or {}
        placement_diffs: list[dict[str, Any]] = []
        pcb_supplier_mismatches: list[dict[str, Any]] = []
        replaced_pcb_summary: list[dict[str, Any]] = []

        if set(b_comps) != set(v_comps):
            failures.append(
                f"{pcb_name}: PCB component set changed "
                f"(removed={sorted(set(b_comps) - set(v_comps))}, added={sorted(set(v_comps) - set(b_comps))})"
            )

        for des in sorted(set(b_comps) & set(v_comps), key=designator_sort_key):
            bc, vc = b_comps[des], v_comps[des]
            dx = abs(float(vc["x"]) - float(bc["x"])) if bc["x"] is not None and vc["x"] is not None else 0.0
            dy = abs(float(vc["y"]) - float(bc["y"])) if bc["y"] is not None and vc["y"] is not None else 0.0
            drot = _angle_diff_deg(bc.get("rotation"), vc.get("rotation"))
            fp_same = bc.get("footprint") == vc.get("footprint")
            layer_same = bc.get("layer") == vc.get("layer")
            if dx > coord_tol or dy > coord_tol or drot > angle_tol or not fp_same or not layer_same:
                placement_diffs.append(
                    {
                        "designator": des,
                        "before": {"x": bc["x"], "y": bc["y"], "rotation": bc["rotation"], "layer": bc["layer"], "footprint": bc["footprint"]},
                        "after": {"x": vc["x"], "y": vc["y"], "rotation": vc["rotation"], "layer": vc["layer"], "footprint": vc["footprint"]},
                    }
                )
            if des in expected_all:
                after_sup = normalize_lcsc_id(vc.get("supplierId"))
                if check_pcb_supplier and after_sup != expected_all[des]:
                    pcb_supplier_mismatches.append(
                        {
                            "designator": des,
                            "expected_lcsc": expected_all[des],
                            "actual_lcsc": after_sup,
                        }
                    )
                replaced_pcb_summary.append(
                    {
                        "designator": des,
                        "footprint": vc.get("footprint"),
                        "x": vc.get("x"),
                        "y": vc.get("y"),
                        "rotation": vc.get("rotation"),
                        "layer": vc.get("layer"),
                        "before_part_class": bc.get("partClass"),
                        "after_part_class": vc.get("partClass"),
                        "before_supplier_id": normalize_lcsc_id(bc.get("supplierId")),
                        "after_supplier_id": after_sup,
                    }
                )

        if line_delta != 0:
            failures.append(f"{pcb_name}: track lineCount changed by {line_delta:+d}")
        if via_delta != 0:
            failures.append(f"{pcb_name}: viaCount changed by {via_delta:+d}")
        if new_drc or drc_total_delta > 0:
            failures.append(f"{pcb_name}: PCB DRC increased (delta={drc_total_delta:+d}, new_groups={len(new_drc)})")
        if placement_diffs:
            failures.append(f"{pcb_name}: placement/footprint diff on {[p['designator'] for p in placement_diffs]}")
        if pcb_supplier_mismatches:
            failures.append(
                f"{pcb_name}: PCB SupplierId not updated on {[m['designator'] for m in pcb_supplier_mismatches]}"
            )

        pcb_checks.append(
            {
                "pcb_name": pcb_name,
                "line_count_before": bp.get("lineCount"),
                "line_count_after": vp.get("lineCount"),
                "line_delta": line_delta,
                "via_count_before": bp.get("viaCount"),
                "via_count_after": vp.get("viaCount"),
                "via_delta": via_delta,
                "drc_before_violations": bp.get("drcViolationCount"),
                "drc_after_violations": vp.get("drcViolationCount"),
                "drc_delta": drc_total_delta,
                "new_drc_items": new_drc,
                "placement_diffs": placement_diffs,
                "pcb_supplier_mismatches": pcb_supplier_mismatches,
                "replaced_components": replaced_pcb_summary,
                "pcb_equivalent": (
                    set(b_comps) == set(v_comps)
                    and line_delta == 0
                    and via_delta == 0
                    and not new_drc
                    and drc_total_delta <= 0
                    and not placement_diffs
                    and not pcb_supplier_mismatches
                ),
            }
        )

    return {
        "passed": len(failures) == 0,
        "failures": failures,
        "bom_diff_count": len(bom_diff),
        "bom_diff": bom_diff,
        "schematics": schematic_checks,
        "pcbs": pcb_checks,
    }


class PromotionError(EdaCliError):
    """Raised when promoting a verified staging directory or its manifest into place fails."""

    def __init__(self, message: str, *, output_dir_polluted: bool) -> None:
        super().__init__(message)
        self.output_dir_polluted = output_dir_polluted


def _promote_variant_atomically(
    staging_dir: Path,
    target_dir: Path,
    manifest_path: Path,
    manifest_text: str,
) -> None:
    """Move staging_dir and manifest into place together; roll back prior target_dir on any error."""
    manifest_tmp = target_dir.parent / f".olr_manifest_{target_dir.name}_{uuid.uuid4().hex[:8]}.tmp"
    backup_old: Path | None = None
    manifest_backup: Path | None = None
    target_moved_to_backup = False
    staging_moved_to_target = False
    manifest_moved_to_backup = False
    manifest_promoted = False
    try:
        manifest_tmp.write_text(manifest_text, encoding="utf-8")
        if target_dir.exists():
            backup_old = target_dir.parent / f".olr_old_{target_dir.name}_{uuid.uuid4().hex[:8]}"
            _move_retry(target_dir, backup_old)
            target_moved_to_backup = True
        _move_retry(staging_dir, target_dir)
        staging_moved_to_target = True
        if manifest_path.exists():
            manifest_backup = target_dir.parent / f".olr_old_manifest_{target_dir.name}_{uuid.uuid4().hex[:8]}"
            _move_retry(manifest_path, manifest_backup)
            manifest_moved_to_backup = True
        _move_retry(manifest_tmp, manifest_path)
        manifest_promoted = True
    except Exception as exc:
        polluted = False
        if manifest_tmp.exists():
            try:
                manifest_tmp.unlink()
            except OSError:
                pass
        if manifest_promoted and manifest_path.exists():
            try:
                manifest_path.unlink()
            except OSError:
                polluted = True
        if manifest_moved_to_backup and manifest_backup and manifest_backup.exists() and not manifest_path.exists():
            try:
                _move_retry(manifest_backup, manifest_path)
            except OSError:
                polluted = True
        if staging_moved_to_target and target_dir.exists():
            try:
                if not staging_dir.exists():
                    _move_retry(target_dir, staging_dir)
                else:
                    _rmtree_retry(target_dir, ignore_errors=False)
            except OSError:
                polluted = True
        if target_moved_to_backup and backup_old and backup_old.exists():
            if not target_dir.exists():
                try:
                    _move_retry(backup_old, target_dir)
                except OSError:
                    polluted = True
            else:
                polluted = True
        raise PromotionError(
            f"Failed to promote verified variant to {target_dir}: {exc}",
            output_dir_polluted=polluted,
        ) from exc

    if backup_old and backup_old.exists():
        _rmtree_retry(backup_old, ignore_errors=True)
    if manifest_backup and manifest_backup.exists():
        try:
            manifest_backup.unlink()
        except OSError:
            pass


def apply_plan(
    cli_path: str | Path,
    source_project: str | Path,
    plan: dict[str, Any],
    *,
    output_dir: str | Path | None = None,
    policy_path: str | Path | None = None,
    force: bool = False,
    sync_pcb: bool = True,
    verify_reopen: bool = True,
    keep_failed_staging: bool = False,
    inject_failure_at: int | None = None,
    headless: bool = False,
    timeout_ms: int = 120000,
) -> dict[str, Any]:
    """Derive an isolated `_lowcost` copy of source_project, apply replacements, and close-reopen verify."""
    src_dir, src_manifest = resolve_eprj3_path(source_project)
    target_dir = Path(output_dir).expanduser().resolve() if output_dir else _default_variant_dir(src_dir)
    if _is_overlapping_path(src_dir, target_dir):
        raise EdaCliError(
            f"Refusing in-place modification: output directory ({target_dir}) overlaps source directory ({src_dir})."
        )
    if target_dir.exists() and not force:
        raise EdaCliError(
            f"Output directory already exists: {target_dir}. Choose another --out-dir or pass --force."
        )

    original_hashes = compute_project_hashes(src_dir)
    replacements = [dict(r) for r in (plan.get("planned_replacements") or ())]
    if not replacements:
        return {
            "schema_version": "0.1",
            "tool_version": __version__,
            "applied_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "status": "NO_OP",
            "ok": True,
            "message": "方案中无计划替换项，已保持原工程不动，未生成新副本。",
            "source_dir": str(src_dir),
            "output_dir": None,
            "manifest_path": None,
            "original_sha256_unchanged": True,
            "original_file_count": len(original_hashes),
        }

    policy = load_safety_policy(policy_path)
    allow_preferred = bool((plan.get("constraints") or {}).get("allow_preferred", True))
    allowed_classes = {"basic", "preferred"} if allow_preferred else {"basic"}

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = target_dir.parent / f".olr_staging_{target_dir.name}_{uuid.uuid4().hex[:8]}"
    shutil.copytree(src_dir, staging_dir)
    staging_manifest = staging_dir / src_manifest.name
    staging_hashes_before = compute_project_hashes(staging_dir)

    baseline_snapshot: dict[str, Any] | None = None
    apply_result: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    error_message: str | None = None
    failed_staging_kept: str | None = None

    try:
        # Session 1: capture baseline snapshot on staging copy, verify target C-codes via lib_Device, apply & save.
        with eda_session(
            cli_path,
            project_path=staging_manifest,
            headless=headless,
            reuse_existing=False,
        ) as (sid, _):
            baseline_snapshot = invoke_js(cli_path, sid, CAPTURE_SNAPSHOT_JS, timeout_ms=timeout_ms)
            target_ids = sorted({str(r["target"]["lcsc"]).upper() for r in replacements})
            live_devs = fetch_lib_devices(cli_path, sid, target_ids, timeout_ms=45000)

            js_payload_items: list[dict[str, Any]] = []
            for idx, rep in enumerate(replacements, start=1):
                tgt_lcsc = str(rep["target"]["lcsc"]).upper()
                dev = live_devs.get(tgt_lcsc)
                if not dev or not dev.get("libraryUuid") or not dev.get("name"):
                    raise EdaCliError(f"Target device {tgt_lcsc} could not be resolved via eda.lib_Device.getByLcscIds.")
                live_other = dev.get("otherProperty") or {}
                live_class = normalize_part_class(live_other.get("JLCPCB Part Class"))
                if live_class not in allowed_classes:
                    raise EdaCliError(
                        f"Target device {tgt_lcsc} has live JLCPCB Part Class '{live_class}', outside {sorted(allowed_classes)}."
                    )
                live_spec = extract_resistor_spec_from_eda_props(live_other, dev)
                ok_spec, spec_reasons = check_replacement_non_downgrade(rep["source_spec"], live_spec, policy)
                if not ok_spec:
                    raise EdaCliError(
                        f"Target device {tgt_lcsc} failed live non-downgrade gate for {rep['designator']}: {', '.join(spec_reasons)}"
                    )
                injected = inject_failure_at is not None and idx == inject_failure_at
                js_payload_items.append(
                    {
                        "designator": rep["designator"],
                        "unique_id": rep.get("unique_id"),
                        "schematic_name": rep["schematic_name"],
                        "page_name": rep.get("page_name"),
                        "primitive_id": "olr-injected-missing-primitive" if injected else rep.get("primitive_id"),
                        "force_raw_primitive_id": injected,
                        "source_lcsc": rep.get("source_lcsc"),
                        "target_lcsc": tgt_lcsc,
                        "library_uuid": dev["libraryUuid"],
                        "device_name": dev["name"],
                    }
                )

            apply_result = invoke_js(
                cli_path,
                sid,
                APPLY_BATCH_JS,
                args={
                    "replacements": js_payload_items,
                    "reservedKeys": list(RESERVED_SOURCE_UPDATE_KEYS),
                    "syncPcb": sync_pcb,
                },
                timeout_ms=timeout_ms,
            )

        if not isinstance(apply_result, dict) or apply_result.get("ok") is not True:
            error_message = (
                str(apply_result.get("error"))
                if isinstance(apply_result, dict) and apply_result.get("error")
                else "Batch replace failed inside JLCEDA Pro."
            )
            raise EdaCliError(error_message)

        # Wait briefly for file handles released after window destruction before hashing / reopening.
        time.sleep(0.5)
        staging_hashes_after = compute_project_hashes(staging_dir)
        changed_files = _diff_hashes(staging_hashes_before, staging_hashes_after)

        if verify_reopen:
            # Session 2: brand-new open from disk so verification reads truly persisted files, never memory cache.
            with eda_session(
                cli_path,
                project_path=staging_manifest,
                headless=headless,
                reuse_existing=False,
            ) as (verify_sid, _):
                variant_snapshot = invoke_js(cli_path, verify_sid, CAPTURE_SNAPSHOT_JS, timeout_ms=timeout_ms)
            verification = compare_board_snapshots(
                baseline_snapshot or {},
                variant_snapshot,
                replacements,
                check_pcb_supplier=sync_pcb,
            )
            verification["changed_disk_files"] = changed_files
            sch_updated = any(f.endswith(".esch2") for f in changed_files)
            pcb_updated = any(f.endswith(".epcb2") for f in changed_files)
            has_pcbs = bool((variant_snapshot or {}).get("pcbs"))
            verification["sch_disk_updated"] = sch_updated
            verification["pcb_disk_updated"] = pcb_updated
            if not sch_updated:
                verification["passed"] = False
                verification["failures"].append("disk persistence check failed: no .esch2 file hash changed")
            if sync_pcb and has_pcbs and not pcb_updated:
                verification["passed"] = False
                verification["failures"].append("disk persistence check failed: no .epcb2 file hash changed after importChanges")
            if not verification["passed"]:
                raise EdaCliError(
                    "Close-reopen equivalence verification failed: " + "; ".join(verification["failures"])
                )

        # Build manifest and hash staging BEFORE swapping target_dir so heavy I/O stays outside the
        # critical move window and any failure rolls back target_dir + manifest without deleting backup_old.
        original_after = compute_project_hashes(src_dir)
        orig_changed = _diff_hashes(original_hashes, original_after)
        variant_hashes = compute_project_hashes(staging_dir)
        manifest_path = manifest_path_for_variant(target_dir)
        manifest_data = {
            "schema_version": "0.1",
            "tool_version": __version__,
            "created_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "source_dir": str(src_dir),
            "source_manifest": str(src_manifest),
            "variant_dir": str(target_dir),
            "variant_manifest": str(target_dir / src_manifest.name),
            "original_file_count": len(original_hashes),
            "original_file_hashes": original_hashes,
            "variant_file_count": len(variant_hashes),
            "variant_file_hashes": variant_hashes,
            "changed_files_relative": changed_files,
            "planned_replacements": replacements,
            "pricing_profile": (plan.get("constraints") or {}).get("profile_id"),
            "estimated_feeder_fee_saved": (plan.get("summary") or {}).get("estimated_feeder_fee_saved"),
            "currency": (plan.get("constraints") or {}).get("currency"),
        }
        manifest_text = json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n"
        _promote_variant_atomically(staging_dir, target_dir, manifest_path, manifest_text)

        return {
            "schema_version": "0.1",
            "tool_version": __version__,
            "applied_at": manifest_data["created_at"],
            "status": "APPLIED_AND_VERIFIED" if verify_reopen else "APPLIED_UNVERIFIED",
            "ok": len(orig_changed) == 0,
            "source_dir": str(src_dir),
            "output_dir": str(target_dir),
            "manifest_path": str(manifest_path),
            "original_sha256_unchanged": len(orig_changed) == 0,
            "original_changed_files": orig_changed,
            "original_file_count": len(original_hashes),
            "changed_disk_files": changed_files,
            "apply_result": apply_result,
            "verification": verification,
        }
    except Exception as exc:
        output_dir_polluted = bool(isinstance(exc, PromotionError) and exc.output_dir_polluted)
        if staging_dir.exists():
            if keep_failed_staging:
                failed_staging_kept = str(staging_dir)
            else:
                _rmtree_retry(staging_dir, ignore_errors=True)
        original_after = compute_project_hashes(src_dir)
        orig_changed = _diff_hashes(original_hashes, original_after)
        return {
            "schema_version": "0.1",
            "tool_version": __version__,
            "applied_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "status": "ABORTED_POLLUTED" if output_dir_polluted else "ABORTED_AND_DISCARDED",
            "ok": False,
            "error": str(exc),
            "inject_failure_at": inject_failure_at,
            "source_dir": str(src_dir),
            "output_dir": str(target_dir),
            "output_dir_polluted": output_dir_polluted,
            "staging_discarded": not staging_dir.exists(),
            "failed_staging_dir": failed_staging_kept,
            "original_sha256_unchanged": len(orig_changed) == 0,
            "original_changed_files": orig_changed,
            "original_file_count": len(original_hashes),
            "apply_result": apply_result,
            "verification": verification,
        }


def verify_variant(
    cli_path: str | Path,
    source_project: str | Path,
    variant_project: str | Path,
    *,
    plan: dict[str, Any] | None = None,
    manifest_path: str | Path | None = None,
    headless: bool = False,
    timeout_ms: int = 120000,
) -> dict[str, Any]:
    """Independently open both source and variant .eprj3 projects from disk and verify equivalence."""
    src_dir, src_manifest = resolve_eprj3_path(source_project)
    var_dir, var_manifest = resolve_eprj3_path(variant_project)

    replacements = list((plan or {}).get("planned_replacements") or ())
    manifest_check: dict[str, Any] | None = None
    mpath = Path(manifest_path).expanduser().resolve() if manifest_path else manifest_path_for_variant(var_dir)
    if mpath.is_file():
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        if not replacements:
            replacements = list(mdata.get("planned_replacements") or ())
        recorded = mdata.get("original_file_hashes")
        if isinstance(recorded, dict):
            current_src = compute_project_hashes(src_dir)
            changed = _diff_hashes(recorded, current_src)
            manifest_check = {
                "manifest_path": str(mpath),
                "original_sha256_unchanged": len(changed) == 0,
                "original_changed_files": changed,
            }

    src_hashes = compute_project_hashes(src_dir)
    var_hashes = compute_project_hashes(var_dir)

    with temp_project_copy(src_manifest) as (_, ro_src):
        with eda_session(cli_path, project_path=ro_src, headless=headless, reuse_existing=False) as (sid1, _):
            baseline = invoke_js(cli_path, sid1, CAPTURE_SNAPSHOT_JS, timeout_ms=timeout_ms)
    with temp_project_copy(var_manifest) as (_, ro_var):
        with eda_session(cli_path, project_path=ro_var, headless=headless, reuse_existing=False) as (sid2, _):
            variant = invoke_js(cli_path, sid2, CAPTURE_SNAPSHOT_JS, timeout_ms=timeout_ms)

    expected_replacements = replacements if (plan is not None or manifest_check is not None) else None
    comparison = compare_board_snapshots(baseline, variant, expected_replacements)
    comparison["changed_disk_files"] = _diff_hashes(src_hashes, var_hashes)
    if manifest_check and not manifest_check["original_sha256_unchanged"]:
        comparison["passed"] = False
        comparison["failures"].append("original_project_hashes_changed_since_apply_manifest")

    return {
        "schema_version": "0.1",
        "tool_version": __version__,
        "verified_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "source_dir": str(src_dir),
        "variant_dir": str(var_dir),
        "manifest_check": manifest_check,
        **comparison,
    }


def rollback_variant(
    target: str | Path,
    *,
    verify_only: bool = False,
) -> dict[str, Any]:
    """Remove a manifest-tracked derived variant copy and verify the original project's SHA-256."""
    raw_path = Path(target).expanduser().resolve()
    if raw_path.is_file() and raw_path.name.endswith(".olr_manifest.json"):
        mpath = raw_path
    else:
        mpath = manifest_path_for_variant(raw_path)
    if not mpath.is_file():
        raise EdaCliError(
            f"Manifest file not found: {mpath}. Refusing to delete an untracked directory without .olr_manifest.json."
        )

    mdata = json.loads(mpath.read_text(encoding="utf-8"))
    src_dir = Path(mdata["source_dir"]).resolve()
    var_dir = Path(mdata["variant_dir"]).resolve()
    if _is_overlapping_path(src_dir, var_dir):
        raise EdaCliError(f"Safety refusal: manifest variant_dir ({var_dir}) overlaps source_dir ({src_dir}).")

    removed_variant = False
    removed_staging: list[str] = []
    if not verify_only:
        if var_dir.exists():
            shutil.rmtree(var_dir)
            removed_variant = True
        prefix = f".olr_staging_{var_dir.name}_"
        if var_dir.parent.is_dir():
            for child in var_dir.parent.iterdir():
                if child.is_dir() and child.name.startswith(prefix):
                    shutil.rmtree(child, ignore_errors=True)
                    removed_staging.append(str(child))
        mpath.unlink(missing_ok=True)

    recorded_hashes = mdata.get("original_file_hashes") or {}
    current_hashes = compute_project_hashes(src_dir)
    changed = _diff_hashes(recorded_hashes, current_hashes)
    return {
        "schema_version": "0.1",
        "tool_version": __version__,
        "rolled_back_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "verify_only": verify_only,
        "ok": len(changed) == 0,
        "source_dir": str(src_dir),
        "variant_dir": str(var_dir),
        "variant_removed": removed_variant,
        "staging_dirs_removed": removed_staging,
        "manifest_removed": not verify_only and not mpath.exists(),
        "original_file_count": len(current_hashes),
        "original_sha256_unchanged": len(changed) == 0,
        "original_changed_files": changed,
    }


def render_verify_markdown(report: dict[str, Any]) -> str:
    """Format a verification dict (from verify_variant or apply_plan['verification']) as Markdown."""
    ver = report.get("verification") if "verification" in report and isinstance(report.get("verification"), dict) else report
    lines = [
        f"# 跨端无损复验报告（{'PASS' if ver.get('passed') else 'FAIL'}）",
        "",
    ]
    if report.get("source_dir"):
        lines.append(f"- **原工程目录**：`{report['source_dir']}`")
    if report.get("output_dir") or report.get("variant_dir"):
        lines.append(f"- **派生副本目录**：`{report.get('output_dir') or report.get('variant_dir')}`")
    if "original_sha256_unchanged" in report:
        lines.append(f"- **原工程 SHA-256 零变动**：{'✅ 是' if report['original_sha256_unchanged'] else '❌ 否'}")
    lines.append(f"- **BOM 料号变更数**：{ver.get('bom_diff_count', 0)}")
    if ver.get("changed_disk_files") is not None:
        lines.append(f"- **副本落盘改动文件**：{', '.join(f'`{f}`' for f in ver['changed_disk_files']) or '无'}")
    lines.append("")

    if ver.get("failures"):
        lines.append("## 未通过项")
        lines.append("")
        for fail in ver["failures"]:
            lines.append(f"- ❌ {fail}")
        lines.append("")

    if ver.get("bom_diff"):
        lines.extend(
            [
                "## BOM 料号差异",
                "",
                "| 位号 | 原料号（原分类） | 新料号（新分类） | 原型号 → 新型号 |",
                "|---|---|---|---|",
            ]
        )
        for row in ver["bom_diff"]:
            lines.append(
                f"| `{row['designator']}` | `{row['before_lcsc']}` ({row['before_class']}) | "
                f"`{row['after_lcsc']}` ({row['after_class']}) | {row.get('before_mfr') or '-'} → {row.get('after_mfr') or '-'} |"
            )
        lines.append("")

    for sch in ver.get("schematics") or ():
        eb, ea = sch["erc_before"], sch["erc_after"]
        lines.append(
            f"- **原理图 `{sch['schematic_name']}`**：ERC `{eb['total']} → {ea['total']}`"
            f"（新增 `{len(sch['new_erc_items'])}`），网表等效 `{'✅' if sch['netlist_equivalent'] else '❌'}`"
            f"（引脚号逐一一致：`{'是' if sch['netlist_pin_exact'] else '否（2脚电阻引脚对调）'}`）"
        )
    for pcb in ver.get("pcbs") or ():
        lines.append(
            f"- **PCB `{pcb['pcb_name']}`**：走线 `{pcb['line_count_before']} → {pcb['line_count_after']}`"
            f"（`{pcb['line_delta']:+d}`），过孔 `{pcb['via_count_before']} → {pcb['via_count_after']}`"
            f"（`{pcb['via_delta']:+d}`），DRC 违规 `{pcb['drc_before_violations']} → {pcb['drc_after_violations']}`"
            f"（`{pcb['drc_delta']:+d}`），坐标/角度/封装偏移 `{len(pcb['placement_diffs'])}` 处"
        )
    synced_pcbs = (report.get("apply_result") or {}).get("syncedPcbs") or ()
    for sp in synced_pcbs:
        preserved = sp.get("preservedUntouchedDesignators") or []
        if preserved:
            pairs = ", ".join(
                f"`{p['preservedPcbDesignator']}` (原理图: `{p['schematicDesignator']}`)"
                for p in preserved
            )
            lines.append(
                f"- **保留原 PCB 既有的非目标器件位号（`{sp['pcbName']}`）**：{pairs}"
                "（原板在优化前即存在原理图与 PCB 位号不一致，为避免误改未涉及器件的丝印，同步时已按 `Unique ID` 原样保留；"
                "若采用“原理图 BOM + PCB CPL 坐标表”混搭下单，请人工核对上述既有位号差异，避免贴片位号不匹配）"
            )
    return "\n".join(lines) + "\n"
