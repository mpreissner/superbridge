#!/usr/bin/env node
// SuperBridge: pull the pieces SuperBridge needs out of the user's own
// UniFi Protect install (service.js), so none of it lives in this repo.
//
// Usage: node extract_protect_js.js <service.js> <out_dir> [protect_version]
//
// Writes, under <out_dir>:
//   kdf/mod<KDF>_wrapped.js, kdf/mod<AUX>_wrapped.js     (CommonJS wrappers)
//   crypto_helper/mod<KDF>_body.js, crypto_helper/mod<AUX>_body.js (raw module text)
//   protect_js.json  (module ids, handshake constants, provenance)
//
// File names keep the historical ids (999558 / 552818) whatever the real ids
// in this Protect build are, so kdf_cli.js / e_func.js never change; the real
// ids are recorded in protect_js.json.
//
// Exit codes: 0 ok, 2 usage, 3 not found in service.js, 4 self-test failed.
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");
const crypto = require("crypto");

const KDF_NAME = "999558";
const AUX_NAME = "552818";
const KNOWN_IDS = { kdf: KDF_NAME, aux: AUX_NAME };

function die(code, msg) {
  process.stderr.write(`extract_protect_js: ${msg}\n`);
  process.exit(code);
}

// The bridges module imports the KDF module, then one other module, then the
// auxiliary module, then creates its "devices.bridges" logger. Variable names
// are minified and change between builds; the shape does not.
const ANCHOR = new RegExp(
  "\\(([\\w$]+)\\((\\d+)\\)\\),[\\w$]+=\\1\\(\\d+\\),[\\w$]+=[\\w$]+\\(\\1\\((\\d+)\\)\\)," +
    "[\\w$]+=\\(0,[\\w$]+\\.getLogger\\)\\(\"devices\\.bridges\"\\)"
);

function findIds(src) {
  const m = ANCHOR.exec(src);
  if (m) return { kdf: m[2], aux: m[3], via: "anchor" };
  if (moduleStart(src, KNOWN_IDS.kdf) >= 0 && moduleStart(src, KNOWN_IDS.aux) >= 0) {
    return { ...KNOWN_IDS, via: "known-ids" };
  }
  return null;
}

// Modules are method-shorthand entries in webpack's module object:
//   ,999558(e,t){...}   (or {999558(e,t){...} for the first entry)
function moduleStart(src, id) {
  const re = new RegExp(`[,{](${id}\\([\\w$]+,[\\w$]+(?:,[\\w$]+)?\\)\\{)`);
  const m = re.exec(src);
  return m ? m.index + 1 : -1;
}

// Walk closing braces until "({" + slice + "})" parses as an object literal:
// the first one that does closes the module.
function cutModule(src, id) {
  const start = moduleStart(src, id);
  if (start < 0) return null;
  let pos = src.indexOf("{", start);
  while ((pos = src.indexOf("}", pos + 1)) >= 0) {
    const slice = src.slice(start, pos + 1);
    try {
      new vm.Script(`({${slice}})`);
      return slice;
    } catch (_) {
      // keep walking
    }
  }
  return null;
}

function bufferConst(src, name) {
  const m = new RegExp(`\\b${name}=Buffer\\.from\\(\\[([0-9,\\s]+)\\]\\)`).exec(src);
  if (!m) return null;
  return Buffer.from(m[1].split(",").map((s) => parseInt(s.trim(), 10)));
}

function magicConst(src) {
  const m = /"bridgeInfoGet",\{\}\)\)\.id,[\w$]+=([0-9]+)/.exec(src);
  return m ? parseInt(m[1], 10) : null;
}

// "<id>(e,t){BODY}" -> the CommonJS wrapper kdf_cli.js requires.
function wrap(name, moduleText) {
  const inner = moduleText.slice(moduleText.indexOf("{") + 1, -1);
  return `"use strict";\nfunction mod${name}(e, t) {\n${inner}\n}\nmodule.exports = mod${name};\n`;
}

// Body files are written with the canonical name so e_func.js can load them
// regardless of the build's real id.
function body(name, moduleText) {
  return name + moduleText.slice(moduleText.indexOf("("));
}

function loadWrapped(text) {
  const m = { exports: {} };
  new Function("module", "exports", "require", text)(m, m.exports, require);
  const exportsObj = {};
  m.exports({}, exportsObj);
  return exportsObj;
}

function selfTest(kdfText, auxText, salt) {
  const kdf = loadWrapped(kdfText).default;
  const aux = loadWrapped(auxText).default;
  if (typeof kdf !== "function") throw new Error("KDF module has no default function export");
  if (!aux || aux.length === undefined) throw new Error("auxiliary module has no default array export");
  const out1 = kdf(Buffer.alloc(32, 1), salt, 1);
  if (!out1 || out1.length !== 32) throw new Error(`KDF returned ${out1 && out1.length} bytes, expected 32`);
  const out2 = kdf(Buffer.alloc(32, 1), aux, 1);
  if (!out2 || out2.length !== 32) throw new Error(`KDF(aux) returned ${out2 && out2.length} bytes, expected 32`);
}

function writeFile(p, text, mode) {
  fs.mkdirSync(path.dirname(p), { recursive: true });
  fs.writeFileSync(p, text, { mode: mode || 0o644 });
}

function main() {
  const [srcPath, outDir, protectVersion] = process.argv.slice(2);
  if (!srcPath || !outDir) die(2, "usage: node extract_protect_js.js <service.js> <out_dir> [protect_version]");

  const raw = fs.readFileSync(srcPath);
  const src = raw.toString("utf8");

  const ids = findIds(src);
  if (!ids) die(3, "could not locate the bridge crypto modules (anchor and known ids both missing)");

  const kdfText = cutModule(src, ids.kdf);
  const auxText = cutModule(src, ids.aux);
  if (!kdfText) die(3, `could not cut module ${ids.kdf}`);
  if (!auxText) die(3, `could not cut module ${ids.aux}`);

  const salt = bufferConst(src, "BRIDGE_HANDSHAKE_SALT");
  const nonce = bufferConst(src, "BRIDGE_HANDSHAKE_NONCE");
  const magic = magicConst(src);
  if (!salt || salt.length !== 64) die(3, "BRIDGE_HANDSHAKE_SALT not found or not 64 bytes");
  if (!nonce || nonce.length !== 24) die(3, "BRIDGE_HANDSHAKE_NONCE not found or not 24 bytes");
  if (magic === null) die(3, "bridgeInfoGet magic constant not found");

  const kdfWrapped = wrap(KDF_NAME, kdfText);
  const auxWrapped = wrap(AUX_NAME, auxText);
  try {
    selfTest(kdfWrapped, auxWrapped, salt);
  } catch (e) {
    die(4, `self-test failed: ${e.message}`);
  }

  writeFile(path.join(outDir, "kdf", `mod${KDF_NAME}_wrapped.js`), kdfWrapped);
  writeFile(path.join(outDir, "kdf", `mod${AUX_NAME}_wrapped.js`), auxWrapped);
  writeFile(path.join(outDir, "crypto_helper", `mod${KDF_NAME}_body.js`), body(KDF_NAME, kdfText));
  writeFile(path.join(outDir, "crypto_helper", `mod${AUX_NAME}_body.js`), body(AUX_NAME, auxText));

  const meta = {
    protect_version: protectVersion || null,
    service_js_sha256: crypto.createHash("sha256").update(raw).digest("hex"),
    extracted_at: new Date().toISOString(),
    located_via: ids.via,
    modules: { kdf: ids.kdf, aux: ids.aux },
    bridge_handshake_salt_hex: salt.toString("hex"),
    bridge_handshake_nonce_hex: nonce.toString("hex"),
    bridge_info_magic: magic,
  };
  writeFile(path.join(outDir, "protect_js.json"), JSON.stringify(meta, null, 2) + "\n");
  process.stdout.write(
    `ok: modules kdf=${ids.kdf} aux=${ids.aux} (via ${ids.via}), protect=${meta.protect_version || "?"}\n`
  );
}

main();
