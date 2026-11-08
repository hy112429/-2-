package com.touguang.center.service;
import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;
import static org.mockito.ArgumentMatchers.*;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.boot.info.BuildProperties;
import org.springframework.data.redis.core.RedisCallback;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.jdbc.core.JdbcTemplate;

class HealthWhiteboxTest {
    @Test @SuppressWarnings("unchecked") void healthyDependenciesReportUp() {
        var mysql=mock(JdbcTemplate.class);var redis=mock(StringRedisTemplate.class);
        ObjectProvider<BuildProperties> version=mock(ObjectProvider.class);
        when(mysql.queryForObject("SELECT 1",Integer.class)).thenReturn(1);
        doReturn("PONG").when(redis).execute(any(RedisCallback.class));
        var result=new HealthService(mysql,redis,version).inspect();
        assertEquals("UP",result.status());assertEquals("未知",result.version());
    }
    @Test @SuppressWarnings("unchecked") void dependencyFailureDoesNotLeakConnectionDetails() {
        var mysql=mock(JdbcTemplate.class);var redis=mock(StringRedisTemplate.class);
        ObjectProvider<BuildProperties> version=mock(ObjectProvider.class);
        when(mysql.queryForObject("SELECT 1",Integer.class)).thenThrow(new RuntimeException("fixture-sensitive-connection"));
        doThrow(new RuntimeException("fixture-sensitive-connection")).when(redis).execute(any(RedisCallback.class));
        var result=new HealthService(mysql,redis,version).inspect();
        assertEquals("DOWN",result.status());assertEquals("DOWN",result.mysql().status());assertEquals("DOWN",result.redis().status());
        assertFalse(result.toString().contains("fixture-sensitive-connection"));
    }
    @Test @SuppressWarnings("unchecked") void unexpectedProbeValuesAreDown() {
        var mysql=mock(JdbcTemplate.class);var redis=mock(StringRedisTemplate.class);
        ObjectProvider<BuildProperties> version=mock(ObjectProvider.class);
        when(mysql.queryForObject("SELECT 1",Integer.class)).thenReturn(0);
        doReturn("NO").when(redis).execute(any(RedisCallback.class));
        assertEquals("DOWN",new HealthService(mysql,redis,version).inspect().status());
    }
}
