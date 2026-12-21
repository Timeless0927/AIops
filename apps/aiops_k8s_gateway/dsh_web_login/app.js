const form = document.querySelector('#login');
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = form.querySelector('button');
  const status = document.querySelector('#status');
  button.disabled = true;
  status.textContent = '正在登录…';
  try {
    const response = await fetch('/auth/login', {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({username: form.username.value, password: form.password.value, session_mode: 'cookie'}),
    });
    form.password.value = '';
    if (!response.ok) throw new Error('login');
    window.location.replace(window.location.hash === '#image-delivery' ? '/dsh/image-delivery' : '/dsh/');
  } catch {
    form.password.value = '';
    status.textContent = '登录失败，请检查平台账号或稍后重试。';
    button.disabled = false;
  }
});
