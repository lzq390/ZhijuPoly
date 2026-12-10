# Included only by the twenty-workspace portal serving the compiled platform.
index index.html;
client_max_body_size 25m;
proxy_http_version 1.1;
proxy_set_header Host $http_host;
proxy_set_header X-Forwarded-Host $http_host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_read_timeout 120s;
proxy_send_timeout 120s;
gzip on;
gzip_types text/css application/javascript application/json application/wasm image/svg+xml;

location = /internal { return 404; }
location = /api { return 308 /api/; }
location = /health { proxy_pass http://platform_api; }
location ^~ /api/v1/auth/ { proxy_pass http://workspace_authority; }
location = /api/v1/openscience/workspace-ticket { proxy_pass http://workspace_authority; }
location ^~ /api/v1/monomer-dft/ {
    proxy_pass http://platform_api;
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_max_temp_file_size 0;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    proxy_pass_header X-Accel-Buffering;
    gzip off;
}
location /api/ { proxy_pass http://platform_api; }
location ^~ /assets/ketcher/ {
    rewrite ^(/assets/ketcher/[^/]+)/retry/[0-9]+/(.*)$ $1/$2 break;
    try_files $uri =404;
    gzip_static on;
    expires 365d;
}
location /assets/ { try_files $uri =404; expires 365d; }
location / { try_files $uri $uri/ /index.html; expires -1; }
