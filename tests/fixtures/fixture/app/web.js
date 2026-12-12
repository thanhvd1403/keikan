const cp = require('child_process');
function handle(req, res, el) {
  cp.exec('ls ' + req.query.dir);
  el.innerHTML = req.query.html;
  eval(req.query.code);
  const agent = new https.Agent({ rejectUnauthorized: false });
}
