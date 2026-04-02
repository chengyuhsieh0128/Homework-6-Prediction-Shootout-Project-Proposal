from pathlib import Path
import os

# Limit thread usage in Jupyter/Windows to reduce hard kernel crashes.
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"

import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import rasterio
from pykrige.ok import OrdinaryKriging
from rasterio.transform import from_bounds
from scipy.interpolate import NearestNDInterpolator
from scipy.spatial.distance import cdist
from sklearn.ensemble import RandomForestRegressor

DATA_DIR = Path("./data")
if not DATA_DIR.exists():
    DATA_DIR = Path(".")

OUTPUT_DIR = Path("./outputs")
FIG_DIR = OUTPUT_DIR / "figures"
OUTPUT_DIR.mkdir(exist_ok=True)
FIG_DIR.mkdir(parents=True, exist_ok=True)

COUNTIES = ["\u82b1\u84ee\u7e23", "\u5b9c\u862d\u7e23"]

plt.rcParams["font.sans-serif"] = [
    "Microsoft JhengHei",
    "Taipei Sans TC Beta",
    "Arial Unicode MS",
    "sans-serif",
]
plt.rcParams["axes.unicode_minus"] = False
plt.style.use("seaborn-v0_8-whitegrid")


def get_time_column(df):
    if "DateTime" in df.columns:
        return "DateTime"
    if "phenomenonTime" in df.columns:
        return "phenomenonTime"
    raise KeyError("No supported time column found in the rainfall CSV.")


def event_slug(event_name):
    return event_name.split("|")[0].strip().lower().replace(" ", "_")


def save_figure(fig, filename):
    fig.savefig(FIG_DIR / filename, dpi=200, bbox_inches="tight")


def process_colife_csv(filepath, target_time):
    """Read rainfall CSV, filter valid stations, and convert to EPSG:3826."""
    df = pd.read_csv(filepath)
    time_col = get_time_column(df)

    df = df.loc[df[time_col] == target_time].copy()
    df = df.loc[df["CountyName"].isin(COUNTIES)].copy()

    numeric_cols = ["StationLongitude", "StationLatitude", "Past1hr"]
    for col in numeric_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.loc[df["Past1hr"].notna()].copy()
    df = df.loc[~df["Past1hr"].isin([-998, 0])].copy()
    df = df.dropna(subset=["StationLongitude", "StationLatitude"])

    if df.empty:
        raise ValueError(f"{filepath} has no valid stations at {target_time}.")

    gdf = gpd.GeoDataFrame(
        df,
        geometry=gpd.points_from_xy(df["StationLongitude"], df["StationLatitude"]),
        crs="EPSG:4326",
    ).to_crs(epsg=3826)

    x = gdf.geometry.x.to_numpy()
    y = gdf.geometry.y.to_numpy()
    z = gdf["Past1hr"].to_numpy(dtype=float)
    return x, y, z


def export_geotiff(data_array, filename, transform_matrix):
    """Write GeoTIFF after flipping the y axis with np.flipud()."""
    flipped = np.flipud(np.asarray(data_array, dtype=np.float32))
    flipped = np.where(np.isfinite(flipped), flipped, -9999.0).astype(np.float32)

    height, width = flipped.shape
    with rasterio.open(
        filename,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=1,
        dtype="float32",
        nodata=-9999.0,
        crs="EPSG:3826",
        transform=transform_matrix,
    ) as dst:
        dst.write(flipped, 1)


event1_file = DATA_DIR / "rain_20240725.csv"
event2_file = DATA_DIR / "rain_20240708.csv"

x1, y1, z1 = process_colife_csv(event1_file, "2024-07-25 14:00:00")
x2, y2, z2 = process_colife_csv(event2_file, "2024-07-08 17:10:00")

events = {
    "Event 1 | 2024-07-25 14:00": {
        "filepath": event1_file,
        "target_time": "2024-07-25 14:00:00",
        "x": x1,
        "y": y1,
        "z": z1,
    },
    "Event 2 | 2024-07-08 17:10": {
        "filepath": event2_file,
        "target_time": "2024-07-08 17:10:00",
        "x": x2,
        "y": y2,
        "z": z2,
    },
}

for event_name, event in events.items():
    top5 = np.sort(event["z"])[-5:][::-1]
    print(f"{event_name} valid station count: {len(event['z'])}")
    print(f"{event_name} top 5 Past1hr (mm): {np.round(top5, 2)}")
    print("-" * 70)


candidate_models = ["spherical", "exponential"]
variogram_results = {}
best_variograms = {}

for event_name, event in events.items():
    x = event["x"]
    y = event["y"]
    z = event["z"]
    nlags = max(6, min(12, len(z) - 1))

    fig, axes = plt.subplots(1, 2, figsize=(14, 5), sharey=True)
    fig.suptitle(f"{event_name} Variogram Model Comparison", fontsize=14, y=1.02)

    variogram_results[event_name] = {}

    for ax, model_name in zip(axes, candidate_models):
        ok = OrdinaryKriging(
            x,
            y,
            z,
            variogram_model=model_name,
            nlags=nlags,
            weight=True,
            verbose=False,
            enable_plotting=False,
            coordinates_type="euclidean",
        )

        lags = np.asarray(ok.lags, dtype=float)
        experimental_gamma = np.asarray(ok.semivariance, dtype=float)
        _, fitted_gamma = ok.get_variogram_points()
        fitted_gamma = np.asarray(fitted_gamma, dtype=float)

        # PyKrige stores partial sill internally, so convert to full sill.
        psill, vrange, nugget = [float(v) for v in ok.variogram_model_parameters]
        sill = psill + nugget
        rmse = float(np.sqrt(np.nanmean((fitted_gamma - experimental_gamma) ** 2)))

        variogram_results[event_name][model_name] = {
            "rmse": rmse,
            "lags": lags,
            "experimental_gamma": experimental_gamma,
            "fitted_gamma": fitted_gamma,
            "params": {"psill": psill, "range": vrange, "nugget": nugget},
            "sill": sill,
            "range": vrange,
            "nugget": nugget,
        }

        ax.scatter(lags, experimental_gamma, color="red", s=45, label="Experimental points")
        ax.plot(lags, fitted_gamma, color="navy", linewidth=2, label=f"{model_name.title()} fit")
        ax.set_title(f"{model_name.title()} | RMSE = {rmse:.3f}")
        ax.set_xlabel("Lag distance (m)")
        ax.set_ylabel("Semivariance")
        ax.legend()

    fig.tight_layout()
    save_figure(fig, f"{event_slug(event_name)}_variogram_comparison.png")
    plt.show()

    best_model_name = min(
        variogram_results[event_name],
        key=lambda name: variogram_results[event_name][name]["rmse"],
    )
    best_result = variogram_results[event_name][best_model_name]

    best_variograms[event_name] = {
        "model": best_model_name,
        "params": best_result["params"],
        "sill": best_result["sill"],
        "range": best_result["range"],
        "nugget": best_result["nugget"],
        "rmse": best_result["rmse"],
    }

    print(
        f"{event_name} best variogram: {best_model_name.title()} | "
        f"Sill={best_result['sill']:.3f}, "
        f"Range={best_result['range']:.3f}, "
        f"Nugget={best_result['nugget']:.3f}"
    )


def build_prediction_grid(x, y, buffer_m=5000, resolution=1000):
    """Build a 1000 m grid with a 5000 m buffer around station extent."""
    xmin = np.floor((x.min() - buffer_m) / resolution) * resolution
    xmax = np.ceil((x.max() + buffer_m) / resolution) * resolution
    ymin = np.floor((y.min() - buffer_m) / resolution) * resolution
    ymax = np.ceil((y.max() + buffer_m) / resolution) * resolution

    gridx = np.arange(xmin, xmax + resolution, resolution)
    gridy = np.arange(ymin, ymax + resolution, resolution)
    xx, yy = np.meshgrid(gridx, gridy)

    bounds = {
        "xmin": float(xmin),
        "xmax": float(xmax),
        "ymin": float(ymin),
        "ymax": float(ymax),
        "resolution": float(resolution),
    }
    return gridx, gridy, xx, yy, bounds


def run_interpolations(x, y, z, gridx, gridy, best_variogram):
    """Run four interpolation methods and return 2D predictions plus kriging variance."""
    xx, yy = np.meshgrid(gridx, gridy)
    station_points = np.column_stack([x, y])
    grid_points = np.column_stack([xx.ravel(), yy.ravel()])

    nearest_interp = NearestNDInterpolator(station_points, z)
    nearest_grid = nearest_interp(grid_points[:, 0], grid_points[:, 1]).reshape(xx.shape)

    distances = cdist(grid_points, station_points)
    distances[distances < 1.0] = 1.0
    weights = 1.0 / (distances**2)
    idw_grid = (weights @ z) / weights.sum(axis=1)
    idw_grid = idw_grid.reshape(xx.shape)

    ok = OrdinaryKriging(
        x,
        y,
        z,
        variogram_model=best_variogram["model"],
        variogram_parameters=best_variogram["params"],
        verbose=False,
        enable_plotting=False,
        coordinates_type="euclidean",
    )
    kriging_grid, kriging_variance = ok.execute("grid", gridx, gridy, backend="loop")
    kriging_grid = np.asarray(np.ma.filled(kriging_grid, np.nan), dtype=float)
    kriging_variance = np.asarray(np.ma.filled(kriging_variance, np.nan), dtype=float)

    rf = RandomForestRegressor(
        n_estimators=200,
        min_samples_leaf=3,
        random_state=42,
        n_jobs=1,
    )
    rf.fit(station_points, z)
    rf_grid = rf.predict(grid_points).reshape(xx.shape)

    predictions = {
        "Nearest Neighbor": nearest_grid,
        "IDW (power=2)": idw_grid,
        "Ordinary Kriging": kriging_grid,
        "Random Forest": rf_grid,
    }
    return predictions, kriging_variance


interpolation_results = {}

for event_name, event in events.items():
    x = event["x"]
    y = event["y"]
    z = event["z"]

    gridx, gridy, xx, yy, bounds = build_prediction_grid(x, y, buffer_m=5000, resolution=1000)
    predictions, kriging_variance = run_interpolations(
        x,
        y,
        z,
        gridx,
        gridy,
        best_variograms[event_name],
    )

    interpolation_results[event_name] = {
        "gridx": gridx,
        "gridy": gridy,
        "xx": xx,
        "yy": yy,
        "bounds": bounds,
        "predictions": predictions,
        "kriging_variance": kriging_variance,
        "x": x,
        "y": y,
        "z": z,
    }

    resolution = bounds["resolution"]
    extent = [
        bounds["xmin"] - resolution / 2,
        bounds["xmax"] + resolution / 2,
        bounds["ymin"] - resolution / 2,
        bounds["ymax"] + resolution / 2,
    ]

    vmax = z.max() * 1.1
    fig, axes = plt.subplots(2, 2, figsize=(14, 12))
    fig.suptitle(f"{event_name} Four-Method Rainfall Comparison", fontsize=15, y=0.98)

    image = None
    for ax, (method_name, grid_data) in zip(axes.ravel(), predictions.items()):
        image = ax.imshow(
            grid_data,
            extent=extent,
            origin="lower",
            cmap="YlOrRd",
            vmin=0,
            vmax=vmax,
        )
        ax.scatter(x, y, s=18, c="black", edgecolor="white", linewidth=0.4)
        ax.set_title(method_name)
        ax.set_xlabel("Easting (m)")
        ax.set_ylabel("Northing (m)")

    fig.colorbar(image, ax=axes.ravel().tolist(), shrink=0.88, label="Past1hr (mm)")
    fig.tight_layout()
    save_figure(fig, f"{event_slug(event_name)}_four_method_comparison.png")
    plt.show()

    diff = predictions["Ordinary Kriging"] - predictions["Random Forest"]
    diff_limit = np.nanmax(np.abs(diff))
    if not np.isfinite(diff_limit) or diff_limit == 0:
        diff_limit = 1.0

    diff_fig = plt.figure(figsize=(8, 7))
    plt.imshow(
        diff,
        extent=extent,
        origin="lower",
        cmap="RdBu_r",
        vmin=-diff_limit,
        vmax=diff_limit,
    )
    plt.scatter(x, y, s=18, c="black", edgecolor="white", linewidth=0.4)
    plt.colorbar(label="Kriging - RF (mm)")
    plt.title(f"{event_name} Kriging vs RF Difference")
    plt.xlabel("Easting (m)")
    plt.ylabel("Northing (m)")
    diff_fig.tight_layout()
    save_figure(diff_fig, f"{event_slug(event_name)}_kriging_vs_rf_difference.png")
    plt.show()


for event_name, result in interpolation_results.items():
    bounds = result["bounds"]
    resolution = bounds["resolution"]
    extent = [
        bounds["xmin"] - resolution / 2,
        bounds["xmax"] + resolution / 2,
        bounds["ymin"] - resolution / 2,
        bounds["ymax"] + resolution / 2,
    ]

    sigma_map = np.sqrt(np.clip(result["kriging_variance"], a_min=0, a_max=None))

    sigma_fig = plt.figure(figsize=(8, 7))
    plt.imshow(
        sigma_map,
        extent=extent,
        origin="lower",
        cmap="Blues",
    )
    plt.scatter(result["x"], result["y"], s=18, c="black", edgecolor="white", linewidth=0.4)
    plt.colorbar(label="Sigma = sqrt(Kriging variance)")
    plt.title(f"{event_name} Sigma Map")
    plt.xlabel("Easting (m)")
    plt.ylabel("Northing (m)")
    sigma_fig.tight_layout()
    save_figure(sigma_fig, f"{event_slug(event_name)}_sigma_map.png")
    plt.show()


event1_result = interpolation_results["Event 1 | 2024-07-25 14:00"]
event1_bounds = event1_result["bounds"]
event1_resolution = event1_bounds["resolution"]

transform_matrix = from_bounds(
    west=event1_bounds["xmin"] - event1_resolution / 2,
    south=event1_bounds["ymin"] - event1_resolution / 2,
    east=event1_bounds["xmax"] + event1_resolution / 2,
    north=event1_bounds["ymax"] + event1_resolution / 2,
    width=len(event1_result["gridx"]),
    height=len(event1_result["gridy"]),
)

export_geotiff(
    event1_result["predictions"]["Ordinary Kriging"],
    OUTPUT_DIR / "kriging_rainfall.tif",
    transform_matrix,
)
export_geotiff(
    event1_result["kriging_variance"],
    OUTPUT_DIR / "kriging_variance.tif",
    transform_matrix,
)
export_geotiff(
    event1_result["predictions"]["Random Forest"],
    OUTPUT_DIR / "rf_rainfall.tif",
    transform_matrix,
)

print(
    "GeoTIFF export complete:",
    OUTPUT_DIR / "kriging_rainfall.tif",
    OUTPUT_DIR / "kriging_variance.tif",
    OUTPUT_DIR / "rf_rainfall.tif",
)
