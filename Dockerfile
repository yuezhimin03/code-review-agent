FROM python:3.12-slim

WORKDIR /app
COPY code_review_agent ./code_review_agent
COPY examples ./examples
COPY tests ./tests
COPY README.md LICENSE ./

# No third-party dependencies: standard library only.
# DEEPSEEK_API_KEY is passed at runtime via -e, never baked into the image.
ENTRYPOINT ["python", "-m", "code_review_agent"]
CMD ["--help"]
