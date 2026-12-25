// Executes the real (obfuscated) Ubiquiti module 999558/552818 functions directly,
// extracted verbatim from service.js, to compute E(nvrAnonymousDeviceId, bridgeInfoGetId)
// exactly as the NVR's own code does -- avoids guessing the algorithm.
//
// Usage: node e_func.js <hex_concat_no_dashes>
// Prints: hex output of m999558.default(Buffer.from(hexInput,'hex'), m552818.default, 1)

const fs = require('fs');
const path = require('path');

function loadModule(bodyPath) {
  const src = fs.readFileSync(bodyPath, 'utf8');
  // Body files are "<id>(a,b){...}"; rebuild as a named function whatever the
  // parameter names are in this Protect build.
  const open = src.indexOf('){');
  const fnSrc = 'function __mod' + src.slice(src.indexOf('('), open) + '){' + src.slice(open + 2);
  const wrapped = fnSrc + '\nreturn __mod;';
  const factory = new Function(wrapped);
  const modFn = factory();
  const moduleObj = {};
  const exportsObj = {};
  modFn(moduleObj, exportsObj);
  return exportsObj;
}

const dir = __dirname;
const m999558 = loadModule(path.join(dir, 'mod999558_body.js'));
const m552818 = loadModule(path.join(dir, 'mod552818_body.js'));

const hexInput = process.argv[2];
if (!hexInput) {
  console.error('usage: node e_func.js <hex>');
  process.exit(1);
}
const buf = Buffer.from(hexInput, 'hex');
const out = m999558.default(buf, m552818.default, 1);
process.stdout.write(Buffer.from(out).toString('hex'));
