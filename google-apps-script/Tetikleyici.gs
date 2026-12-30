/**
 * BIST saatlik tarama icin Google Apps Script tetikleyicisi.
 *
 * script.google.com uzerinde zaman tetikleyicisiyle calisir ve GitHub
 * Actions uzerindeki "tarama-sonuc.yml" is akisini workflow_dispatch ile
 * baslatir.
 *
 * GITHUB_TOKEN asagidaki AYARLAR bloguna yazilir. Token iceren bu dosyayi
 * public GitHub deposuna yuklemeyin; sadece Apps Script projesinde tutun.
 *
 * Kurulum: kurZamanlayici() bir kez calistirilir.
 * Test:    testEt() veya testZorla() calistirilir.
 */

const AYARLAR = {
  GITHUB_TOKEN: '',
  OWNER: 'fkcengizhan-crypto',
  REPO: 'mszigzagmostarama2',
  WORKFLOW: 'tarama-sonuc.yml',
  REF: 'main'
};

const TR_TZ = 'Europe/Istanbul';
const SAAT_BASLANGIC = 10;
const SAAT_BITIS = 18;

function kurZamanlayici() {
  const mevcut = ScriptApp.getProjectTriggers();
  mevcut.forEach(function (t) {
    if (t.getHandlerFunction() === 'zamanliTetik') {
      ScriptApp.deleteTrigger(t);
    }
  });

  // Saatlik tetikleyici; gun/saat filtresi zamanliTetik icinde Istanbul
  // saatine gore uygulanir. nearMinute(30) tetiklemeyi :30 civarina getirir.
  ScriptApp.newTrigger('zamanliTetik')
    .timeBased()
    .everyHours(1)
    .nearMinute(30)
    .create();

  Logger.log('Saatlik tetikleyici kuruldu. Calisma penceresi: ' +
    'Pazartesi-Cuma ' + SAAT_BASLANGIC + ':30-' + SAAT_BITIS + ':30 (Europe/Istanbul).');
}

function kaldirZamanlayici() {
  const mevcut = ScriptApp.getProjectTriggers();
  let sayi = 0;
  mevcut.forEach(function (t) {
    if (t.getHandlerFunction() === 'zamanliTetik') {
      ScriptApp.deleteTrigger(t);
      sayi++;
    }
  });
  Logger.log('Kaldirilan tetikleyici sayisi: ' + sayi);
}

function zamanliTetik() {
  const simdi = new Date();
  const gun = Number(Utilities.formatDate(simdi, TR_TZ, 'u'));       // 1=Pazartesi ... 7=Pazar
  const saat = Number(Utilities.formatDate(simdi, TR_TZ, 'H'));      // 0-23 Istanbul

  if (gun > 5) {
    Logger.log('Hafta sonu, tetikleme atlandi.');
    return;
  }
  if (saat < SAAT_BASLANGIC || saat > SAAT_BITIS) {
    Logger.log('Calisma penceresi disinda (' + saat + ':xx Istanbul), tetikleme atlandi.');
    return;
  }

  const anahtar = 'bist-' + Utilities.formatDate(simdi, TR_TZ, 'yyyyMMdd-HH');
  const cache = CacheService.getScriptCache();
  if (cache.get(anahtar)) {
    Logger.log('Bu saat icin GitHub zaten tetiklendi: ' + anahtar);
    return;
  }

  if (githubTetikle(false)) {
    cache.put(anahtar, '1', 6 * 60 * 60);
  }
}

function githubTetikle(force) {
  const token = AYARLAR.GITHUB_TOKEN;
  const owner = AYARLAR.OWNER;
  const repo = AYARLAR.REPO;
  const workflow = AYARLAR.WORKFLOW;
  const ref = AYARLAR.REF;

  if (!token || token.indexOf('BURAYA_') === 0 || !owner || !repo || !workflow || !ref) {
    Logger.log('Eksik AYARLAR alani: GITHUB_TOKEN, OWNER, REPO, WORKFLOW ve REF doldurulmali.');
    return false;
  }

  const url = 'https://api.github.com/repos/' +
    encodeURIComponent(owner) + '/' + encodeURIComponent(repo) +
    '/actions/workflows/' + encodeURIComponent(workflow) + '/dispatches';

  const payload = { ref: ref };
  if (force === true) {
    payload.inputs = { force: 'true' };
  }

  const options = {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28'
    },
    payload: JSON.stringify(payload),
    muteHttpExceptions: true
  };

  const response = UrlFetchApp.fetch(url, options);
  const code = response.getResponseCode();
  if (code === 204 || code === 200) {
    Logger.log('GitHub Actions tetiklendi: ' + owner + '/' + repo +
      ' | workflow=' + workflow + ' | ref=' + ref + ' | force=' + (force === true));
    return true;
  }

  Logger.log('GitHub tetikleme hatasi: HTTP ' + code + ' | ' + response.getContentText());
  return false;
}

function testEt() {
  githubTetikle(false);
}

function testZorla() {
  githubTetikle(true);
}
