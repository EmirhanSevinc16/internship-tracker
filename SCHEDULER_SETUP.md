# Windows Görev Zamanlayıcı (Task Scheduler) Kurulum Rehberi

Bu rehber, `run_daily.bat` dosyasını yerel Windows makinenizde günde bir kez otomatik çalıştırmak için gerekli adımları özetler. (GitHub Actions cron tetikleyicisi devre dışı bırakılmıştır; böylece Google Drive veritabanında çakışma olmaz.)

## Ön Kontroller (Kurulum Öncesi)
1. Proje dizininde `.env` içinde `GEMINI_API_KEY` tanımlı olmalıdır.
2. `profile/master_profile.md`, `profile/scoring_rubric.md`, `profile/boycott_list.md` dosyaları yerinde olmalıdır.
3. Google Drive Service Account anahtar dosyası (`internship-tracker-516116-2590557ee165.json`) proje kök dizininde olmalıdır.
4. Çıktılar otomatik olarak `logs/run_YYYY-MM-DD.log` dosyasına yazılır (`logs/` klasörü `.gitignore` ile hariç tutulur). Eşzamanlı çalışma kilidi `logs/orchestrator.lock` (2 saat zaman aşımı) tarafından yönetilir.

---

## Adım Adım Task Scheduler Kurulumu

1. **Görev Zamanlayıcı'yı Açın:** `Win + R` tuşlarına basın, `taskschd.msc` yazıp Enter'a basın.
2. **Yeni Görev Oluşturun:** Sağ panelden **Görev Oluştur... (Create Task...)** seçeneğine tıklayın (*Temel Görev Oluştur* yerine bunu kullanın ki tüm gelişmiş ayarlar açılsın).
3. **Genel (General) Sekmesi:**
   - **Ad:** `Internship Tracker Daily Scrape`
   - **Güvenlik seçenekleri:** *"Yalnızca kullanıcı oturum açtığında çalıştır"* (veya bilgisayar kilitliyken/oturum kapalıyken de çalışsın isterseniz *"Kullanıcı oturum açmış olsun veya olmasın çalıştır"*).
4. **Tetikleyiciler (Triggers) Sekmesi:**
   - **Yeni... (New...)** → **Günlük (Daily)** seçin.
   - **Başlangıç saati:** İstediğiniz saat (ör. `09:15:00` veya `19:00:00`), **Yineleme:** Her `1` günde bir.
   - **Etkin (Enabled)** kutusunun işaretli olduğundan emin olun ve **Tamam** deyin.
5. **Eylemler (Actions) Sekmesi:**
   - **Yeni... (New...)** → **Eylem:** *Program başlat (Start a program)*.
   - **Program/komut dosyası:** `C:\Users\emirh\PycharmProjects\iş_ilanı_toplayıcı\run_daily.bat`
   - **Başlangıç konumu (Start in - ÖNEMLİ):** `C:\Users\emirh\PycharmProjects\iş_ilanı_toplayıcı`
6. **Koşullar (Conditions) Sekmesi:**
   - **Güç (Power):**
     - *"Görevi çalıştırmak için bilgisayarı uyandır (Wake the computer to run this task)"* kutusunu **işaretleyin**.
     - Dizüstü kullanıyorsanız *"Görevi yalnızca bilgisayar AC gücündeyse başlat"* kutusunu ihtiyacınıza göre kaldırabilirsiniz.
   - **Ağ (Network):**
     - *"Yalnızca aşağıdaki ağ bağlantısı varsa başlat (Start only if the following network connection is available)"* kutusunu **işaretleyin** ve **Herhangi bir bağlantı (Any connection)** seçin.
7. **Ayarlar (Settings) Sekmesi:**
   - *"Zamanlanmış bir başlangıç kaçırılırsa görevi en kısa sürede çalıştır (Run task as soon as possible after a scheduled start is missed)"* kutusunu **işaretleyin**.
   - *"Görev zaten çalışıyorsa aşağıdaki kural geçerlidir"* açılır listesinden **"Yeni bir örnek başlatma (Do not start a new instance)"** seçeneğini seçin.
   - *"Görev şundan uzun sürerse durdur"*: `1 saat` (veya `2 saat`).
8. **Kaydet ve Test Et:**
   - **Tamam** ile kaydedin.
   - Görev listesinde `Internship Tracker Daily Scrape` üzerine sağ tıklayıp **Çalıştır (Run)** diyerek `logs/run_YYYY-MM-DD.log` dosyasına log düştüğünü doğrulayın.
