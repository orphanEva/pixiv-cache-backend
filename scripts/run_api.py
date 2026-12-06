"""Run Uvicorn without a separate text logging configuration."""
import uvicorn


def main():
    from app.main import app
    uvicorn.run(app, host="0.0.0.0", port=8000, log_config=None, access_log=False)


if __name__ == "__main__":
    main()
