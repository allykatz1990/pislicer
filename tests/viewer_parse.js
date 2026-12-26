// Checks viewer.js's G-code parser under Node (run by test_app.py).
const v = require("../app/static/viewer.js");
const fs = require("fs");
const g = v.parse(fs.readFileSync(process.argv[2], "utf8"));
process.stdout.write(JSON.stringify({ vertices: g.vertices, layers: g.layerEnd.length,
  z: g.layerZ, bbox: g.bbox, types: Object.keys(g.types) }));
