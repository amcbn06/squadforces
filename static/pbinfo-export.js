/* Runs on pbinfo.ro, in the member's own browser, from the bookmarklet that /pbinfo builds out of this very function
   (pbinfoExport.toString()), so it has to be one self-contained function with no outside names.

   It reads the submission history of the profile that is open (pbinfo.ro/profil/<name>), then opens the Squadforces
   import page with it in the URL fragment (which is never sent to any server), where the member reviews and
   confirms. No pbinfo password or cookie leaves the browser, and nothing is sent anywhere until the member presses
   "Import" on that page.

   Layout it relies on: pbinfo.ro/profil/<name>/probleme carries the whole history in a script, as
   `const vectorSurse = [["YYYY-MM-DD", problem number, "name", class, score], ...];` (newest first, a negative score
   where there is none). If pbinfo changes this the import page says nothing was found rather than guessing. */
function pbinfoExport(origin) {
  // The tab is opened now, while the click still counts as the member's own action, so no popup blocker stops it;
  // it is pointed at the import page once the history has been read.
  var tab = window.open('', '_blank');
  function send(data) {
    var url = origin + '/pbinfo#' + encodeURIComponent(JSON.stringify(data));
    if (tab) tab.location.href = url; else window.location.href = url;
  }
  var me = /^\/profil\/([^\/?#]+)/.exec(location.pathname);
  if (!me) { send({ error: 'not-profile' }); return; }
  var handle = decodeURIComponent(me[1]);
  fetch('/profil/' + encodeURIComponent(handle) + '/probleme', { credentials: 'same-origin' })
    .then(function (response) { return response.text(); })
    .then(function (page) {
      var start = page.indexOf('const vectorSurse = ');
      var end = start < 0 ? -1 : page.indexOf(';', page.indexOf(']]', start));
      var list = null;
      if (page.indexOf('const vectorSurse = [];') >= 0) list = [];
      else if (start >= 0 && end > start) {
        try { list = JSON.parse(page.slice(start + 'const vectorSurse = '.length, end)); } catch (e) { list = null; }
      }
      if (!Array.isArray(list)) { send({ handle: handle, error: 'not-found' }); return; }
      var rows = [], names = {};
      for (var i = 0; i < list.length; i++) {
        var s = list[i];
        rows.push([String(s[0]), +s[1], +s[4]]);
        names[s[1]] = s[2];
      }
      send({ handle: handle, rows: rows, names: names });
    })
    .catch(function () { send({ handle: handle, error: 'not-found' }); });
}
