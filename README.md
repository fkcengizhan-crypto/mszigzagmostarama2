# ZigZag + MOST — BIST Tarama ve Sinyal Sonuç Sistemi

BIST tüm paylar (XUTUM) üzerinde **ZigZag (HH onayı) + MOST** stratejisini long-only olarak tarar, geçmiş sinyallerin güncel durumunu raporlar. Tüm çıktılar bağımsız (offline) HTML raporlarıdır; veriler `yfinance` üzerinden temettü/bölünme düzeltmeli (`auto_adjust=True`) olarak çekilir.

> Sadece long. Aşağı yönlü işlem yoktur.

## Proje Yapısı

| Yol | Görev |
|---|---|
| `Strateji.py` | Strateji motoru, zigzag/MOST göstergeleri, tüm pay taraması ve sinyal HTML raporu |
| `Sonuc.py` | `Taramalar/` raporlarındaki sinyalleri toplar, güncel durum + grafik + istatistik HTML'i üretir |
| `TaramaZamanli.py` | BIST açık gün kontrolü yapar; sırasıyla `Strateji.py --acma-yok` ve `Sonuc.py --acma-yok` çalıştırır |
| `.github/workflows/tarama-sonuc.yml` | GitHub Actions iş akışı: tarama, sonuç, raporların repoya commit'i |
| `google-apps-script/Tetikleyici.gs` | `script.google.com` saatlik tetikleyicisi (GitHub Actions `workflow_dispatch`) |
| `Taramalar/` | Tarih-saat adlı tarama raporları (`YYYYMMDD_HHMM.html`) |
| `Sonuclar.html` | Sinyal sonuç raporu (ana dizinde tek dosya, her çalıştırmada yenilenir) |
| `index.html` | `Sonuclar.html` kopyası; GitHub Pages kök adresi bu dosyayı açar |
| `.nojekyll` | GitHub Pages'in dosyaları Jekyll işlemeden sunmasını sağlar |
| `requirements.txt` | Python bağımlılıkları |

## Strateji Kuralları

1. **ZigZag pivotları:** Bir tepe/dip ancak `Depth` bar sonra onaylanır; onaysız pivot dikkate alınmaz.
2. **HH kurulumu:** Yeni onaylı tepe (HH), önceki onaylı tepenin üzerinde olmalı. Onaylandığında takip başlar; stop-loss = bu yükselişin önceki onaylı ZigZag dibi.
3. **Takip:** Kapanış stop-loss altına inerse kurulum iptal olur.
4. **Giriş:** Takip sırasında kapanışın MOST çizgisini yukarı kesmesi (kesişim barı kapanışı). HH onay barı ile aynı bar dahildir.
5. **Çıkış:** MOST'un aşağı dönmesi (EMA'nın MOST'u aşağı kesmesi, kapanış onaylı) veya kapanışın stop-loss altına inmesi.
6. Tek pozisyon, sadece long. Çıkıştan sonra yeni HH kurulumu gerekir.

### Zaman Dilimi Profilleri (`TIMEFRAME_PARAMS`)

| Profil | Depth | Deviation % | Backstep | MOST Uzunluk | MOST % |
|---|---:|---:|---:|---:|---:|
| **1d — Günlük** | 10 | 5.0 | 2 | 13 | 3.0 |
| **1h — Saatlik** | 3 | 1.0 | 1 | 13 | 3.0 |

Günlük profil günlük grid #1, saatlik profil ise günlükte devam eden pozisyon filtresiyle birlikte kullanılmak üzere saatlik grid #1 sonucudur; raporda "Günlükte Devam Eden + Saatlikte Yeni Sinyal" bölümü bu kombinasyonu kullanır.

## Gereksinimler

- Python 3.11+
- `pandas`, `numpy`, `requests`, `yfinance`

```bash
pip install -r requirements.txt
```

## Kullanım

### 1. Tarama — `Strateji.py`

```bash
python Strateji.py
python Strateji.py --zaman-dilimi 1d
python Strateji.py --zaman-dilimi 1h
python Strateji.py --acma-yok
```

- Varsayılan mod `ikisi`dir: günlük ve saatlik tarama birlikte çalışır, ardından rapor `Taramalar/YYYYMMDD_HHMM.html` olarak yazılır.
- Evren: Borsa İstanbul bülten CSV'sinden güncel **XUTUM (BIST Tüm Paylar)** bileşenleri (~575 sembol). Günlük veri 2y, saatlik veri 2y (yfinance 1h sınırı 730 gün).
- `--acma-yok`: Raporu tarayıcıda açmadan üretir (CI için).
- Parametre override (yalnızca `1d` veya `1h` modunda):

```bash
python Strateji.py --zaman-dilimi 1h --derinlik 3 --sapma 1.0 --backstep 1 --most-uzunluk 13 --most-yuzde 3.0
```

**İkisi modu rapor sırası:**
1. Günlükte Devam Eden + Saatlikte Yeni Sinyal
2. Sadece Saatlik Sinyal
3. Sadece Günlük Sinyal

### 2. Sinyal Sonuçları — `Sonuc.py`

```bash
python Sonuc.py
python Sonuc.py --acma-yok
python Sonuc.py --dizin "Taramalar"
```

- `Taramalar/*.html` içindeki tüm rapor şablonlarını okur, sinyalleri `(zaman dilimi, sembol, bar)` anahtarıyla tekilleştirir (aynı barın tekrar taramalarında en yeni rapor geçerlidir).
- Her sinyali kaydındaki zaman dilimi ve parametrelerle `evaluate_symbol` üzerinden taze veride yeniden çalıştırır; açık/kapanan, çıkış nedeni, çıkış barı/fiyatı, tutma süresi ve getiriyi hesaplar. Parametreleri eşleşmeyen eski sinyaller için bar bazlı yaklaşık hesap (`Yaklaşık` etiketi) devreye girer.
- Çıktı: ana dizinde **`Sonuclar.html`** (tek dosya, üzerine yazılır; `--acma-yok` haricinde Chrome'da açılır).

**Rapor içeriği:**
- **BIST 100 (XU100) Strateji Durumu:** Sayfa başlığının yanında `BIST100: Saatlik … / Günlük …` biçiminde; endeksin günlük ve saatlik ZigZag + MOST profiline göre devam edip etmediği (`Devam ediyor` / `Yeni Sinyal` / `Takip` / `Devam etmiyor` / `Veri yok`). Üzerine gelince giriş/stop/son fiyat/getiri/tutma veya son kapanan işlem özeti görünür.
- Özet kartlar (genel toplam en üstte; ayrıca `Günlük (1d)` ve `Saatlik (1h)` bölümlerinde zaman dilimine özel tekrar): Toplam Sinyal, Açık Pozisyon, Kapanan İşlem, Kazanma Oranı, Ort. Getiri (Kapanan), Profit Factor, Toplam Getiri (Açık), Ort. Getiri (Açık), Kârda / Zararda (AÇIK).
- SVG grafikler (genel + `Günlük (1d)` ve `Saatlik (1h)` bölümlerinde ayrı ayrı): Durum Dağılımı (donut), Kümülatif Getiri Eğrisi, İşlem Getirileri (bar), Çıkış Nedenleri.
- Ayrıntılı istatistik tablosu: Günlük / Saatlik / Toplam kırılımı (kapanan, kazanan/kaybeden, kazanma oranı, ort./medyan/en iyi/en kötü getiri, profit factor, ort. tutma, MOST/Stop çıkış sayıları).
- Açık Pozisyonlar ve Kapanan İşlemler tabloları (sembol, şirket, zaman dilimi, sinyal barı, giriş, stop, son/çıkış fiyatı, getiri, tutma, kaynak rapor).

### 3. Zamanlı Çalıştırıcı — `TaramaZamanli.py`

```bash
python TaramaZamanli.py
python TaramaZamanli.py --dry-run
python TaramaZamanli.py --force
```

- Hafta sonu, resmi tatil ve yarım gün kontrolünü yapar (2026–2027 tatil takvimi).
- Açıksa `Strateji.py --acma-yok` → `Sonuc.py --acma-yok` sırasıyla çalışır; loglar `Loglar/zamanli_YYYYMMDD.log` dosyasına yazılır (repoya eklenmez).
- `--force`: tatil kontrolünü atlar (test için). `--dry-run`: sadece kararı yazar.

## GitHub Actions ve Raporların Saklanması

`.github/workflows/tarama-sonuc.yml` yalnızca `workflow_dispatch` ile tetiklenir (kendi başına cron'u yoktur).

1. Bağımlılıkları kurar.
2. `TaramaZamanli.py` çalıştırır (`force` girdisi true ise `--force` ile).
3. Yeni `Taramalar/YYYYMMDD_HHMM.html` raporunu, güncel `Sonuclar.html` dosyasını ve `Sonuclar.html` kopyası olan `index.html` dosyasını repoya commit edip `main` dalına push eder.
4. `Sonuclar.html`, `index.html`, `Taramalar/*.html` ve logları artifact olarak yükler.

- HTML çıktıları `.gitignore` dışındadır; repoda izlenir ve her başarılı çalıştırmada güncellenir.
- Commit/push için `contents: write` izni kullanılır. Depo ayarlarında **Settings → Actions → General → Workflow permissions** bölümünden **Read and write permissions** seçilmelidir.
- Artifact adı `bist-sonuclar-<çalıştırma_no>`; saklama süresi 30 gündür.

## GitHub Pages

- Kaynak: `main` dalı / `(root)`.
- `index.html`, `Sonuclar.html` dosyasının kopyası olduğu için kök adres güncel sinyal sonuç raporunu açar.
- Yayın adresi: `https://fkcengizhan-crypto.github.io/mszigzagmostarama2/`
- `Sonuclar.html` dosyasına doğrudan erişim de korunur.

## Google Apps Script Tetikleyicisi

Amaç: `script.google.com` üzerindeki ücretsiz saatlik tetikleyiciyle GitHub Actions `workflow_dispatch` çağrısı yapmak. Böylece ayrıca GitHub `schedule` cron'u kullanılmaz ve çift tetikleme oluşmaz.

### Kurulum

1. `script.google.com` üzerinde yeni bir Apps Script projesi açın; proje saat dilimini `Europe/Istanbul` yapın.
2. `google-apps-script/Tetikleyici.gs` içeriğini projeye yapıştırın.
3. `AYARLAR` bloğundaki `GITHUB_TOKEN` alanına tokeni yazın:

| Alan | Değer |
|---|---|
| `GITHUB_TOKEN` | GitHub Personal Access Token |
| `OWNER` | `fkcengizhan-crypto` |
| `REPO` | `mszigzagmostarama2` |
| `WORKFLOW` | `tarama-sonuc.yml` |
| `REF` | `main` |

- **Fine-grained token:** yalnızca `mszigzagmostarama2` deposuna erişim; `Actions: Read and write`, `Contents: Read-only`.
- **Classic token:** `repo` ve `workflow` kapsamları.

Token repoya eklenmez; yalnızca Apps Script projesindeki kodun içinde tutulur.

4. `kurZamanlayici()` fonksiyonunu bir kez çalıştırıp izin isteğini onaylayın.
5. `testEt()` veya `testZorla()` ile test edin.

### Fonksiyonlar

| Fonksiyon | Açıklama |
|---|---|
| `kurZamanlayici()` | Saatlik tetikleyiciyi kurar/yeniler. |
| `kaldirZamanlayici()` | Saatlik tetikleyiciyi kaldırır. |
| `zamanliTetik()` | Zaman tetikleyicisinin çağırdığı fonksiyon. |
| `testEt()` | GitHub Actions'ı normal modda elle tetikler. |
| `testZorla()` | GitHub Actions'ı `force=true` ile tetikler. |

- `zamanliTetik`, Europe/Istanbul saatine göre Pazartesi–Cuma 10:00–18:59 arasındaki saatlerde GitHub Actions çağrısı yapar.
- Aynı saat içinde ikinci kez tetiklemeyi `CacheService` engeller.
- BIST tatil ve yarım gün kararı Python tarafındaki `TaramaZamanli.py` tarafından verilir.

## Notlar

- Tüm veriler `auto_adjust=True` ile çekilir; sinyal fiyatları temettü/bölünme düzeltmelidir.
- 1h veri yfinance tarafında en fazla 730 gün geriye gider; saatlik tarama bu nedenle 2y pencereyle sınırlıdır.
- Tarama raporları `Taramalar/` altında birikir; `Sonuc.py` hepsini tarar.
- HTML raporlarında tema seçimi `localStorage` ile hatırlanır; arama kutusu sembol/şirket filtreler.
- `TaramaZamanli.py` içindeki BIST tatil takvimi 2026–2027 yıllarını kapsar. Sonraki yıllar için `BIST_CLOSED` / `BIST_HALF_DAYS` listeleri güncellenmelidir.
