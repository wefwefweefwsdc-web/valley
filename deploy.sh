#!/bin/bash
set -e

echo "=== SAT Platform Backend Deployment ==="

# Check if .env file exists
if [ ! -f .env ]; then
    echo "ERROR: .env file not found!"
    echo "Copy .env.example to .env and fill in the values:"
    echo "  cp .env.example .env"
    exit 1
fi

# Source environment variables (handles comments, inline comments, and spaces)
set -a
while IFS= read -r line || [[ -n "$line" ]]; do
    # Skip empty lines and comment lines
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    # Remove inline comments and trailing whitespace
    line=$(echo "$line" | sed 's/[[:space:]]*#.*$//' | sed 's/[[:space:]]*$//')
    # Skip if line is now empty
    [[ -z "$line" ]] && continue
    # Export the variable
    eval "export $line"
done < .env
set +a

# Check required variables
if [ -z "$POSTGRES_PASSWORD" ]; then
    echo "ERROR: POSTGRES_PASSWORD is not set in .env"
    exit 1
fi

if [ -z "$JWT_SECRET_KEY" ]; then
    echo "ERROR: JWT_SECRET_KEY is not set in .env"
    exit 1
fi

if [ -z "$CLOUDFLARE_TUNNEL_TOKEN" ]; then
    echo "WARNING: CLOUDFLARE_TUNNEL_TOKEN is not set. Tunnel service will not start."
fi

echo "Building and starting containers..."
docker compose -f docker-compose.prod.yml up -d --build

echo "Waiting for database to be ready..."
sleep 10

echo "Running database migrations..."
docker compose -f docker-compose.prod.yml exec -T backend alembic upgrade head

echo ""
echo "=== Deployment Complete ==="
echo "Backend API: http://localhost:8000"
echo "API Docs: http://localhost:8000/api/v1/docs"
echo "Health Check: http://localhost:8000/health"
echo ""
echo "Useful commands:"
echo "  docker compose -f docker-compose.prod.yml logs -f        # View logs"
echo "  docker compose -f docker-compose.prod.yml ps             # Check status"
echo "  docker compose -f docker-compose.prod.yml down           # Stop services"
echo "  docker compose -f docker-compose.prod.yml restart        # Restart all"
