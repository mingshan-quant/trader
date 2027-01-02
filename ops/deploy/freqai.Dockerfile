# 官方 FreqAI 镜像补齐同版客户端。CCXT 4.6.0 要求镜像内的 urllib3 2.8.0。
FROM freqtradeorg/freqtrade@sha256:9142d736250e92ee049d99ce958f1e4d34c11ce41c45548496ab34d22c945525
RUN printf '%s\n' \
    'freqtrade-client==2026.12 --hash=sha256:704789032b161fc9767bc7866cd6bf5aa1db4964432bf66d3225c297baeaa464' \
    'ccxt==4.6.0 --hash=sha256:51076bf7e4aab10e94c6e0e07a24a507fd31198afd075f80ad28f820399e458d' \
    'numpy==2.6.0 --hash=sha256:36bd76d5de4638a9e9557e867de74853b309235e7fb4861a41ad8cc88b8c800a' \
    'pyarrow==27.0.0 --hash=sha256:074845e705ba9f56a4ddbdd602a4e94ec55bce4c2c1055ac59112dfd43e76927' \
    'fastapi==0.170.9 --hash=sha256:b2bf329442b4689cc48d9f9661fb233836406e737cba69be08b014ed57e137ec' \
    'plotly==7.3.0 --hash=sha256:b8f1723ead232c788fd26f1d49d2635d99f0040fc3b4a2544c4d90c490af6e95' \
    'xgboost==3.5.0 --hash=sha256:8c11aec48d8fa5cac306bfd9ff5667bfa5a65a83cdfdee10377b9cc1c761f039' \
    | python -m pip install --user --no-cache-dir --disable-pip-version-check --no-deps --only-binary=:all: --require-hashes -r /dev/stdin \
    && python -m pip check
