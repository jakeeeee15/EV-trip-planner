# EV Pitstop Navigator

An amenity-aware electric vehicle (EV) route planner built for Indian highways. Instead of treating charging stops as purely technical detours, **EV Pitstop Navigator** finds compatible chargers along your route corridor, minimizes detour penalties, calculates exact State-of-Charge (SoC) top-ups and charging times, and pairs every pitstop with nearby restaurants, cafes, and food courts.

---

## Features

- **Indian EV Database (`ev_data.py`):** Searchable catalog of 65+ EV models available in India (from Tata Tiago EV and MG Comet EV to Mahindra BE 6, Tata Nexon EV, Hyundai Ioniq 5, and BYD Seal) with nominal range and plug specifications (`CCS2` DC fast charging vs. `Type 2` AC).
- **Realistic Range & Window Slicing:** Applies an `80%` highway efficiency factor, maintains a `15%` battery reserve buffer, and slices long-distance routes into targeted low-battery charging windows based on your starting SoC and desired pitstop charge level.
- **Multi-Source Charger Discovery:** Queries and deduplicates stations concurrently across three independent sources:
  1. **Bureau of Energy Efficiency (BEE) EV Directory** (keyless Indian public charger registry)
  2. **OpenChargeMap API v3** (optional API key for expanded station metadata and power ratings)
  3. **OpenStreetMap via Overpass API** (corridor-wide `around` queries along sampled route geometry)
- **Corridor-First, Minimum-Detour Selection:** Searches within a tight `2.5 km` highway corridor first and escalates to a `12 km` detour radius only when no corridor stations are found. Measures real driving detour overhead via OSRM and ranks candidates by minimum detour time, charging power, and food proximity.
- **Per-Stop Charging Plan:** Computes arrival SoC, target SoC, energy required (`kWh`), and estimated charging duration (`minutes`) for each pitstop based on vehicle capacity and charger output (`kW`).
- **Interactive Map & Location Confirmation:** Uses Nominatim autocomplete with explicit location confirmation, preview pins, route polylines, pitstop markers, and walking-distance food tags rendered on Leaflet.js.

---

## Tech Stack

- **Backend:** Python 3.11+, FastAPI, Uvicorn, HTTPX (async), Pydantic, Jinja2
- **Frontend:** Vanilla HTML/CSS/JavaScript, Leaflet.js, OpenStreetMap tiles
- **External APIs:** Nominatim (geocoding), OSRM (routing & detour calculation), BEE EV Charging Directory, OpenChargeMap v3, Overpass API

---

## Project Structure

```text
ev-pitstop-navigator/
├── main.py                 # FastAPI routes, request validation, and template rendering
├── planner.py              # Async routing, multi-source charger aggregation, detour & charge math
├── ev_data.py              # Indian EV model catalog, claimed ranges, and connector specs
├── requirements.txt        # Python dependencies
├── .gitignore              # Excludes .env, virtual environments, and __pycache__
└── templates/
    └── index.html          # Dark-mode UI, searchable dropdowns, sliders, and Leaflet map
```

---

## Getting Started

### 1. Clone the Repository

```bash
git clone [https://github.com/jakeeeee15/ev-pitstop-navigator.git](https://github.com/jakeeeee15/ev-pitstop-navigator.git)
cd ev-pitstop-navigator
```

### 2. Set Up a Virtual Environment & Install Dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt python-dotenv
```

### 3. Configure Environment Variables (Optional)

The app works out of the box with **zero API keys** using the BEE EV Directory, OpenStreetMap (Overpass), Nominatim, and OSRM. To include additional stations from OpenChargeMap:

1. Register a free application key at [openchargemap.org](https://openchargemap.org/site/profile/applications).
2. Create a `.env` file in the project root (without quotes around the value):

```env
OPENCHARGEMAP_API_KEY=your_openchargemap_api_key
```

### 4. Run the Server

```bash
uvicorn main:app --reload --env-file .env
```

Open `http://127.0.0.1:8000` in your browser.

---

## How the Planning Algorithm Works

1. **Usable Range Calculation:**
   - $\text{Highway Range} = \text{Claimed Range} \times 0.80$
   - $\text{Initial Usable Distance} = \text{Highway Range} \times \max(0.05, \text{Start SoC} - 0.15)$
   - $\text{Subsequent Leg Distance} = \text{Highway Range} \times \max(0.10, \text{Target SoC} - 0.15)$
2. **Route Slicing:** If the OSRM driving distance exceeds the initial usable distance, the route polyline is divided into charging windows triggered at `92%` of each leg's safe range budget.
3. **Concurrent Station Aggregation & Deduplication:** For each window, BEE, OpenChargeMap, and Overpass are queried asynchronously. Stations within `120 meters` of each other are merged, retaining the highest reported `kW` rating and combining source attribution.
4. **Detour & Amenity Scoring:** Candidates beyond `1.5 km` from the polyline are routed through OSRM (`Source -> Charger -> Destination`) to compute exact extra driving minutes. Each candidate is scanned within `400 meters` on OpenStreetMap for restaurants, cafes, fast food, and food courts, then ranked by effective detour time.

---

## API Endpoints

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Renders the main web interface (`templates/index.html`). |
| `GET` | `/api/ev-details?car=<model>` | Returns claimed range (`km`) and connector type for a given EV model. |
| `GET` | `/api/locations?q=<query>` | Searches Indian locations via Nominatim for autocomplete confirmation. |
| `POST` | `/api/plan-trip` | Computes the route, charging windows, recommended pitstops, charge plans, and nearby food spots. |

### Sample `POST /api/plan-trip` Payload

```json
{
  "car_model": "Tata Nexon EV (30 kWh)",
  "source": "Pathanamthitta, Kerala, India",
  "destination": "Kozhikode, Kerala, 673001, India",
  "source_coords": {
    "label": "Pathanamthitta, Kerala, India",
    "lat": 9.2648,
    "lon": 76.7870
  },
  "destination_coords": {
    "label": "Kozhikode, Kerala, 673001, India",
    "lat": 11.2588,
    "lon": 75.7804
  },
  "start_soc_pct": 80,
  "target_soc_pct": 85,
  "prefer_food": true
}
```

---

## Roadmap

- Explicit battery capacities (`kWh`) per vehicle in `ev_data.py` for exact charging curves
- Elevation-aware energy consumption adjustments for ghat and hill routes
- Interactive switcher on pitstop cards to inspect runner-up chargers and open direct navigation links

---

## Data Attribution

- Map tiles and amenity/charger POI data &copy; [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors
- Routing powered by [OSRM](http://project-osrm.org/)
- Public EV station data sourced from the [Bureau of Energy Efficiency (BEE)](https://beeindia.gov.in/) directory and [OpenChargeMap](https://openchargemap.org/) (`CC BY 4.0`)
