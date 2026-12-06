resolver 127.0.0.11 valid=15s ipv6=off;
client_max_body_size 8m;
client_body_timeout 120s;
add_header X-Content-Type-Options nosniff always;
add_header Referrer-Policy same-origin always;
add_header X-Frame-Options DENY always;

proxy_http_version 1.1;
proxy_set_header Connection "";
proxy_set_header Host $http_host;
proxy_set_header X-Forwarded-Host $http_host;
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_connect_timeout 10s;
proxy_send_timeout 120s;
proxy_read_timeout 120s;

location /api/ {
    set $api http://api:8000;
    proxy_pass $api$request_uri;
    proxy_request_buffering off;
    proxy_buffering off;
    proxy_cache off;
    gzip off;
}

location / {
    set $web http://web:3000;
    proxy_pass $web$request_uri;
    proxy_buffering off;
}
