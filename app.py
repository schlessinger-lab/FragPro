import marimo

__generated_with = "0.19.11"
app = marimo.App(width="full", app_title="FragPro | Predict & Review")


@app.cell
def _():
    import os
    from pathlib import Path
    import marimo as mo
    from fragpro_app.widget import ReviewWidget

    app_folder = Path(__file__).resolve().parent
    model_folder = Path(os.environ.get(
        "FRAGPRO_MODEL_DIR", str(app_folder / "model")
    ))
    review_folder = Path(os.environ.get(
        "FRAGPRO_REVIEW_DIR", str(app_folder / "reviews")
    ))
    review = mo.ui.anywidget(ReviewWidget(model_folder, review_folder))
    review
    return


if __name__ == "__main__":
    app.run()
