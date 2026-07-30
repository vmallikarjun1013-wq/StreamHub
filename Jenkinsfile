// Jenkins declarative pipeline for StreamHub.
//
// Required Jenkins credentials (Manage Jenkins → Credentials):
//   - "dockerhub-creds"   (Username/Password) — or swap for your registry
//   - "kubeconfig"        (Secret file)        — only needed for the Deploy stage
//
// Required Jenkins plugins: Docker Pipeline, Kubernetes CLI (or `kubectl`
// available on the agent PATH).
pipeline {
    agent any

    options {
        timestamps()
        disableConcurrentBuilds()
    }

    environment {
        IMAGE_NAME = "streamhub"
        REGISTRY   = "docker.io/your-dockerhub-username" // change me
        IMAGE_TAG  = "${env.BUILD_NUMBER}"
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
            }
        }

        stage('Install dependencies') {
            steps {
                sh '''
                    python3 -m venv .ci-venv
                    . .ci-venv/bin/activate
                    pip install --upgrade pip
                    pip install -r requirements.txt
                '''
            }
        }

        stage('Lint / syntax check') {
            steps {
                sh '''
                    . .ci-venv/bin/activate
                    python -m py_compile app.py ai_effects.py
                '''
            }
        }

        stage('Smoke test') {
            steps {
                sh '''
                    . .ci-venv/bin/activate
                    STREAMHUB_DB_PATH=$WORKSPACE/.ci-data/streamhub.db \
                    STREAMHUB_SECRET_KEY=ci-test-key \
                        python -u app.py > server.log 2>&1 &
                    SERVER_PID=$!
                    for i in $(seq 1 20); do
                        sleep 1
                        grep -q "Running on" server.log && break
                    done
                    STATUS=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:5000/)
                    kill $SERVER_PID || true
                    echo "Homepage returned HTTP $STATUS"
                    test "$STATUS" = "200"
                '''
            }
        }

        stage('Build image') {
            steps {
                sh 'docker build -t ${REGISTRY}/${IMAGE_NAME}:${IMAGE_TAG} -t ${REGISTRY}/${IMAGE_NAME}:latest .'
            }
        }

        stage('Push image') {
            steps {
                withCredentials([usernamePassword(credentialsId: 'dockerhub-creds',
                                                   usernameVariable: 'DOCKER_USER',
                                                   passwordVariable: 'DOCKER_PASS')]) {
                    sh '''
                        echo "$DOCKER_PASS" | docker login -u "$DOCKER_USER" --password-stdin
                        docker push ${REGISTRY}/${IMAGE_NAME}:${IMAGE_TAG}
                        docker push ${REGISTRY}/${IMAGE_NAME}:latest
                    '''
                }
            }
        }

        stage('Deploy to Kubernetes') {
            when { branch 'main' }
            steps {
                withCredentials([file(credentialsId: 'kubeconfig', variable: 'KUBECONFIG')]) {
                    sh '''
                        kubectl apply -f k8s/00-namespace.yaml
                        kubectl apply -f k8s/01-config.yaml
                        kubectl apply -f k8s/02-storage.yaml
                        kubectl set image deployment/streamhub-web \
                            streamhub=${REGISTRY}/${IMAGE_NAME}:${IMAGE_TAG} \
                            -n streamhub --record || kubectl apply -f k8s/03-deployment.yaml
                        kubectl apply -f k8s/04-service.yaml
                        kubectl apply -f k8s/06-hpa.yaml
                        kubectl rollout status deployment/streamhub-web -n streamhub --timeout=180s
                    '''
                }
            }
        }
    }

    post {
        always {
            sh 'rm -rf .ci-venv .ci-data server.log || true'
        }
        failure {
            echo 'Build failed — check the stage logs above.'
        }
    }
}
