# CNMV Financial Data Extractor 📊

Extrae **Ingresos, EBIT y Beneficio Neto** de los informes XBRL que las empresas cotizadas envían a la CNMV.

---

## 🚀 Deploy en Render.com (gratis)

### Paso 1 — Sube el código a GitHub

1. Crea una cuenta en [github.com](https://github.com) si no tienes una
2. Crea un repositorio nuevo (puede ser privado)
3. Sube estos 4 archivos:
   ```
   app.py
   requirements.txt
   Procfile
   README.md
   ```

   Puedes hacerlo desde la web de GitHub arrastrando los archivos, o con git:
   ```bash
   git init
   git add .
   git commit -m "Initial commit"
   git remote add origin https://github.com/TU_USUARIO/cnmv-xbrl.git
   git push -u origin main
   ```

### Paso 2 — Despliega en Render

1. Ve a [render.com](https://render.com) y crea una cuenta (es gratis)
2. Haz clic en **"New +"** → **"Web Service"**
3. Conecta tu cuenta de GitHub y selecciona el repositorio
4. Configura el servicio:
   - **Name**: `cnmv-xbrl` (o el que quieras)
   - **Region**: Frankfurt (más cerca de España)
   - **Branch**: `main`
   - **Runtime**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn app:app --bind 0.0.0.0:$PORT --workers 2 --timeout 120`
5. **Plan**: selecciona **Free**
6. Haz clic en **"Create Web Service"**

¡Listo! En 2-3 minutos tendrás tu app en una URL tipo:
```
https://cnmv-xbrl.onrender.com
```

---

## 📋 Archivos del proyecto

| Archivo | Descripción |
|---------|-------------|
| `app.py` | Servidor Flask + scraper CNMV + extractor XBRL + interfaz web |
| `requirements.txt` | Dependencias Python |
| `Procfile` | Comando de arranque para Render |

---

## ⚙️ Cómo funciona

```
Usuario → selecciona empresa
    ↓
Flask scrapea la lista de entidades de la CNMV (ListaIFI.aspx?XBRL=S)
    ↓
Usuario pulsa "Extraer datos" en un informe
    ↓
Flask descarga el ZIP/XBRL del informe de la CNMV
    ↓
Parser XBRL busca los tags IFRS estándar:
  • Ingresos    → ifrs-full:Revenue / RevenueFromContractsWithCustomers
  • EBIT        → ifrs-full:OperatingIncomeLoss / ProfitLossFromOperatingActivities
  • Benef. Neto → ifrs-full:ProfitLoss / ProfitLossAttributableToOwnersOfParent
    ↓
Resultado mostrado en la interfaz
```

---

## ⚠️ Notas importantes

- **Plan gratuito de Render**: la app "duerme" tras 15 min de inactividad y tarda ~30s en volver a arrancar la primera vez. Es normal.
- **Extracción XBRL**: algunos informes usan namespaces propietarios de la CNMV o están en formatos no estándar. En esos casos aparece "N/D". La cobertura es alta para empresas del Ibex 35 que reportan en IFRS.
- **Velocidad**: la extracción descarga y parsea el fichero XBRL en tiempo real; puede tardar 3-10 segundos por informe.

---

## 🛠 Uso en local

```bash
pip install -r requirements.txt
python app.py
# Abre http://localhost:5000
```
