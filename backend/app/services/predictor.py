import xgboost as xgb
import pandas as pd
import numpy as np
from sklearn.metrics import mean_absolute_error, accuracy_score
from app.services.data_fetcher import DataFetcher
from app.models.schemas import PredictionRequest, PredictionResult
import logging

logger = logging.getLogger(__name__)

class StockPredictor:
    """
    XGBoost-based prediction with walk-forward validation.

    CRITICAL DESIGN DECISIONS:
    - We predict DIRECTION (up/down), not exact price. Predicting exact
      prices is a fool's errand and gives users false confidence.
    - Walk-forward validation: split the history into equal chunks of trading
      days, train on chunks 1..N and test on chunk N+1, then slide forward.
      This prevents look-ahead bias.
    - Features use data through day t only; the target is the t -> t+1 move
      (no future data leakage). Accuracy is reported next to the always-up
      baseline on the same test days.
    """

    def __init__(self):
        self.data_fetcher = DataFetcher()

    def predict(self, request: PredictionRequest) -> PredictionResult:
        """Generate prediction with walk-forward validated model."""
        # Fetch 3 years of data (need enough for training + features)
        from datetime import date, timedelta

        end_date = date.today()
        start_date = end_date - timedelta(days=3 * 365)
        df = self.data_fetcher.fetch_historical(request.ticker, start_date, end_date)

        # Build features. Rows with complete features include the newest
        # session; only rows that also have a known next-day return can be
        # used for training. The newest row is the one we forecast from.
        all_features = self._build_features(df)
        feature_cols = [c for c in all_features.columns if c.startswith("feat_")]
        feature_rows = all_features.dropna(subset=feature_cols)
        features_df = feature_rows.dropna(subset=["target_return"])
        forecast_row = feature_rows[feature_cols].iloc[-1:]

        # Walk-forward validation
        wf_accuracy, wf_predictions, baseline = self._walk_forward_validate(features_df)

        # Train final model on ALL labelled data
        X = features_df[feature_cols]
        y = (features_df["target_return"] > 0).astype(int)  # 1 = up, 0 = down

        model = xgb.XGBClassifier(
            n_estimators=200,
            max_depth=5,
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            random_state=42,
            eval_metric="logloss",
        )
        model.fit(X, y, verbose=False)

        # Get SHAP explanations
        from app.services.explainer import SHAPExplainer

        explainer = SHAPExplainer()
        # Explain the row actually being forecast, not the last training row.
        shap_explanation = explainer.explain(model, forecast_row, feature_cols)

        # Generate forward predictions
        current_price = float(df["close"].iloc[-1])
        # Crypto trades every day; equities only on business days. Infer it
        # from the history itself rather than from the ticker's spelling.
        trades_weekends = bool((pd.DatetimeIndex(df.index).dayofweek >= 5).any())
        predictions = self._generate_forward_predictions(
            model, forecast_row, request.prediction_days, trades_weekends
        )

        # Determine signal
        avg_pred = np.mean([p["predicted_direction"] for p in predictions])
        if avg_pred > 0.6:
            signal = "BUY"
        elif avg_pred < 0.4:
            signal = "SELL"
        else:
            signal = "HOLD"

        return PredictionResult(
            ticker=request.ticker,
            current_price=round(current_price, 2),
            predictions=predictions,
            signal=signal,
            shap_explanation=shap_explanation,
            # All three scores are percentages (0-100), not fractions -- the
            # UI judges walk_forward_score against baseline_accuracy.
            model_accuracy=round(float(wf_accuracy) * 100, 2),
            walk_forward_score=round(float(wf_accuracy) * 100, 2),
            baseline_accuracy=round(float(baseline) * 100, 2),
        )

    def _build_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Build features from OHLCV data.

        No look-ahead: every feature at row t uses data up to and including
        day t's close, and the target at row t is the move from t's close to
        t+1's close -- strictly after every input. (Features used to be
        shifted a further day, which wasted the latest close and made the
        live forecast predict a move that had already happened.)
        """
        features = df.copy()
        close, volume = features["close"], features["volume"]

        # Price-based features
        features["feat_return_1d"] = close.pct_change(1)
        features["feat_return_5d"] = close.pct_change(5)
        features["feat_return_20d"] = close.pct_change(20)

        # Volatility
        features["feat_volatility_20d"] = close.pct_change().rolling(20).std()

        # Moving average ratios
        features["feat_sma_20_ratio"] = close / close.rolling(20).mean()
        features["feat_sma_50_ratio"] = close / close.rolling(50).mean()

        # RSI
        delta = close.diff()
        gain = delta.where(delta > 0, 0).rolling(14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
        rs = gain / loss
        features["feat_rsi"] = 100 - (100 / (1 + rs))

        # Volume features
        features["feat_volume_ratio"] = volume / volume.rolling(20).mean()

        # MACD
        ema12 = close.ewm(span=12).mean()
        ema26 = close.ewm(span=26).mean()
        features["feat_macd"] = ema12 - ema26
        features["feat_macd_signal"] = (ema12 - ema26).ewm(span=9).mean()

        # Target: next-day return (THIS is what we predict). NaN on the
        # newest row, which is why that row is forecast from, not trained on.
        features["target_return"] = close.pct_change(1).shift(-1)

        return features

    def _walk_forward_validate(
        self, df: pd.DataFrame, n_splits: int = 6
    ) -> tuple[float, list, float]:
        """
        Walk-forward validation: the ONLY honest way to validate
        a time-series model.

        Train on expanding window, test on next chunk.

        Returns (accuracy, predictions, baseline). The baseline is the
        accuracy of always predicting "up" on the same test days -- the bar a
        model has to clear, since up-days usually outnumber down-days.
        """
        feature_cols = [c for c in df.columns if c.startswith("feat_")]
        X = df[feature_cols].values
        y = (df["target_return"].values > 0).astype(int)

        split_size = len(df) // (n_splits + 1)
        accuracies = []
        baselines = []
        all_predictions = []

        if split_size == 0:
            logger.warning(
                f"Only {len(df)} rows after feature building -- too few for "
                f"{n_splits} walk-forward splits"
            )
            return 0.5, [], 0.5

        for i in range(1, n_splits + 1):
            # Fold i trains on the first i chunks and tests on chunk i + 1.
            train_end = split_size * i
            test_start = train_end
            test_end = test_start + split_size

            X_train, y_train = X[:train_end], y[:train_end]
            X_test, y_test = X[test_start:test_end], y[test_start:test_end]

            model = xgb.XGBClassifier(
                n_estimators=200,
                max_depth=5,
                learning_rate=0.05,
                random_state=42,
                eval_metric="logloss",
            )
            model.fit(X_train, y_train, verbose=False)

            preds = model.predict(X_test)
            acc = accuracy_score(y_test, preds)
            accuracies.append(acc)
            baselines.append(float(np.mean(y_test)))
            all_predictions.extend(preds.tolist())

        avg_accuracy = float(np.mean(accuracies)) if accuracies else 0.5
        avg_baseline = float(np.mean(baselines)) if baselines else 0.5
        logger.info(
            f"Walk-forward accuracy: {avg_accuracy:.4f} vs always-up "
            f"{avg_baseline:.4f} across {len(accuracies)} splits"
        )
        return avg_accuracy, all_predictions, avg_baseline

    def _generate_forward_predictions(
        self,
        model: xgb.XGBClassifier,
        forecast_row: pd.DataFrame,
        days: int,
        trades_weekends: bool = False,
    ) -> list[dict]:
        """
        Generate forward-looking predictions from the newest session's
        features (forecast_row: one row, built from data through the latest
        close). Day 1 is the next trading day.
        NOTE: Beyond day 1, these are increasingly unreliable -- they are the
        day-1 probability decayed toward 0.5, not separate forecasts.
        """
        from pandas.tseries.offsets import BDay, Day

        step = Day if trades_weekends else BDay
        last_features = forecast_row.values
        last_date = forecast_row.index[-1]

        predictions = []
        prob = model.predict_proba(last_features)[0]

        for day in range(1, days + 1):
            # Forecast horizons are trading days: for equities a Friday
            # close's day-1 forecast is Monday; crypto steps calendar days.
            pred_date = pd.Timestamp(last_date) + step(day)
            # Confidence decays over time (honest)
            decay = 0.85 ** (day - 1)
            adjusted_prob = 0.5 + (prob[1] - 0.5) * decay

            predictions.append({
                "date": pred_date.isoformat(),
                "predicted_direction": round(float(adjusted_prob), 4),
                "confidence": round(float(decay * max(prob)), 4),
                "label": "UP" if adjusted_prob > 0.5 else "DOWN",
                "disclaimer": "Confidence decreases significantly beyond 1-2 days",
            })

        return predictions